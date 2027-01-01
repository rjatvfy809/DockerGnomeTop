import os
import struct
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1] / "extension/collector"))

import collector
import devices
import util

CID = "a" * 64


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


class CgroupTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.cgroup = self.root / f"system.slice/docker-{CID}.scope"
        write(self.cgroup / "cpu.stat", "usage_usec 1000000\nuser_usec 1\n")
        write(self.cgroup / "memory.current", "5000\n")
        write(self.cgroup / "memory.stat", "anon 1\ninactive_file 1000\n")
        write(self.cgroup / "cgroup.procs", "10\n")
        write(self.cgroup / "child/cgroup.procs", "11\n")

    def test_finds_containers_and_reads_usage(self):
        write(self.root / "system.slice/cron.service/cpu.stat", "")
        self.assertEqual(collector.find_cgroups(self.root), {CID: self.cgroup})
        self.assertEqual(collector.read_cpu_usec(self.cgroup), 1_000_000)
        self.assertEqual(collector.read_ram(self.cgroup), 4000)
        self.assertEqual(sorted(collector.cgroup_pids(self.cgroup)), [10, 11])

    def test_cpu_is_share_of_whole_machine(self):
        instance = collector.Collector(self.root, self.root)
        instance.cpus = 4
        self.assertIsNone(instance._cpu(CID, self.cgroup, 10.0))
        write(self.cgroup / "cpu.stat", "usage_usec 3000000\n")
        self.assertEqual(instance._cpu(CID, self.cgroup, 12.0), 25.0)


class AccessTest(unittest.TestCase):
    @staticmethod
    def access(devices=(), mounts=(), env=(), **host):
        return collector.device_access({
            "Config": {"Env": list(env)},
            "HostConfig": {"Devices": [{"PathOnHost": d} for d in devices], **host},
            "Mounts": [{"Source": m} for m in mounts],
        })

    def test_devices_mounts_and_privileged(self):
        everything = {"drm", "nvidia", "npu"}
        self.assertEqual(self.access(), set())
        self.assertEqual(self.access(devices=["/dev/dri/renderD128"]), {"drm"})
        self.assertEqual(self.access(devices=["/dev/nvidia0"]), {"nvidia"})
        self.assertEqual(self.access(devices=["/dev/accel/accel0"]), {"npu"})
        self.assertEqual(self.access(mounts=["/dev"]), everything)
        self.assertEqual(self.access(Privileged=True), everything)
        self.assertEqual(collector.device_access({}), set())

    def test_gpus_option_cdi_and_vendor_runtime(self):
        def request(driver="", ids=None, capabilities=None):
            return self.access(DeviceRequests=[
                {"Driver": driver, "DeviceIDs": ids, "Capabilities": capabilities}])

        self.assertEqual(request(capabilities=[["gpu"]]), {"nvidia"})
        self.assertEqual(request("cdi", ["nvidia.com/gpu=all"]), {"nvidia"})
        self.assertEqual(request("cdi", ["amd.com/gpu=0"]), {"drm"})
        self.assertEqual(request("cdi", ["intel.com/npu=0"]), {"npu"})
        env = ["PATH=/bin", "NVIDIA_VISIBLE_DEVICES=all"]
        self.assertEqual(self.access(env=env, Runtime="nvidia"), {"nvidia"})
        self.assertEqual(self.access(env=env, Runtime="runc"), set())
        self.assertEqual(self.access(env=["NVIDIA_VISIBLE_DEVICES=void"], Runtime="nvidia"), set())


class ContainersTest(unittest.TestCase):
    def test_unavailable_docker_is_not_asked_every_time(self):
        containers = collector.Containers()
        with mock.patch.object(collector, "run", return_value=None) as run:
            for now in (0.0, 1.0, 2.0, 6.0):
                containers.update([CID], now)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(containers.get(CID)["name"], CID[:12])


FDINFO = """pos:\t0
drm-driver:\t{driver}
drm-pdev:\t{pdev}
drm-client-id:\t7
drm-engine-gfx:\t{gfx} ns
drm-engine-compute:\t0 ns
drm-memory-vram:\t1 MiB
drm-memory-gtt:\t2048 KiB
drm-resident-gtt:\t2048 KiB
drm-resident-cpu:\t99 MiB
"""
XE = """drm-driver:\txe
drm-client-id:\t1
drm-cycles-ccs:\t{used}
drm-total-cycles-ccs:\t{whole}
drm-engine-capacity-ccs:\t2
drm-resident-vram0:\t4 MiB
"""


def amd(gfx, pdev="0000:63:00.0", driver="amdgpu"):
    return FDINFO.format(gfx=gfx, pdev=pdev, driver=driver)


class FdinfoTest(unittest.TestCase):
    @staticmethod
    def sample(*steps):
        """Последний замер из нескольких, сделанных с шагом 2 секунды."""
        sampler = collector.FdinfoSampler(Path("/nonexistent"))
        with mock.patch.object(sampler, "_collect", side_effect=steps):
            for index, _ in enumerate(steps):
                result = sampler.sample(CID, Path("/nonexistent"), index * 2.0)
        return result

    def test_first_sample_has_only_memory(self):
        # Три одинаковых дескриптора — один клиент.
        self.assertEqual(self.sample([amd(0)] * 3),
                         {"gpu": None, "npu": None, "memory": 3 * 1024**2})

    def test_load_is_busiest_engine(self):
        self.assertEqual(self.sample([amd(0)], [amd(500_000_000)])["gpu"], 25.0)

    def test_two_cards_are_not_summed(self):
        cards = ("0000:01:00.0", "0000:02:00.0")
        before = [amd(0, pdev) for pdev in cards]
        after = [amd(1_600_000_000, pdev) for pdev in cards]
        self.assertEqual(self.sample(before, after)["gpu"], 80.0)

    def test_npu_client_is_separate(self):
        steps = [[amd(0), amd(value, "0000:64:00.1", "amdxdna_accel_driver")]
                 for value in (0, 1_000_000_000)]
        result = self.sample(*steps)
        self.assertEqual((result["gpu"], result["npu"]), (0.0, 50.0))

    def test_intel_xe_cycles_and_capacity(self):
        result = self.sample([XE.format(used=0, whole=1000)], [XE.format(used=1000, whole=2000)])
        self.assertEqual(result, {"gpu": 50.0, "npu": 0.0, "memory": 4 * 1024**2})

    def test_driver_without_counters_is_unknown(self):
        text = "drm-driver:\tnouveau\ndrm-client-id:\t1\n"
        self.assertIsNone(self.sample([text], [text])["gpu"])

    def test_unused_amdgpu_client_is_zero(self):
        text = "drm-driver:\tamdgpu\ndrm-client-id:\t1\n"
        self.assertEqual(self.sample([text], [text])["gpu"], 0.0)

    def test_failed_exec_is_not_repeated_at_once(self):
        sampler = collector.FdinfoSampler(Path("/nonexistent"))
        with (mock.patch.object(collector, "cgroup_pids", return_value=[1]),
              mock.patch.object(collector, "read_fdinfo", return_value=None),
              mock.patch.object(collector, "inner_pids", return_value={"0:0": [1]}),
              mock.patch.object(collector, "exec_fdinfo", return_value=None) as execute):
            for now in (10.0, 11.0, 12.0, 16.0):
                self.assertIsNone(sampler.sample(CID, Path("/nonexistent"), now))
        self.assertEqual(execute.call_count, 2)

    @staticmethod
    def fake_proc(folder, processes):
        """processes: {pid: (uid, NSpid, время запуска)}."""
        for pid, (uid, numbers, started) in processes.items():
            process = Path(folder) / str(pid)
            process.mkdir()
            ids = "\t".join([str(uid)] * 4)
            process.joinpath("status").write_text(
                f"Name:\tx\nUid:\t{ids}\nGid:\t{ids}\nNSpid:\t{numbers}\n")
            process.joinpath("stat").write_text(f"{pid} (a) b) S {'0 ' * 18}{started} 0\n")
        return Path(folder)

    def asked(self, processes, own):
        """Команды docker exec для контейнера с процессами own."""
        with (tempfile.TemporaryDirectory() as folder,
              mock.patch.object(collector, "cgroup_pids", return_value=own),
              mock.patch.object(collector, "read_fdinfo", return_value=None),
              mock.patch.object(collector, "run", return_value="") as run):
            sampler = collector.FdinfoSampler(self.fake_proc(folder, processes))
            sampler.sample(CID, Path("/nonexistent"), 10.0)
        return [(call.args[0][3], call.args[0][-1]) for call in run.call_args_list]

    def test_only_own_processes_are_read_inside_container(self):
        script = 'grep -sH "^drm-" {}; true'.format
        # Обычный контейнер: номера переводятся в нумерацию контейнера.
        processes = {500: (0, "500\t1", 10), 501: (0, "501\t7", 20), 502: (70, "502\t8", 20)}
        self.assertEqual(self.asked(processes, [500, 501, 502]), [
            ("0:0", script("/proc/1/fdinfo/* /proc/7/fdinfo/*")),
            ("70:70", script("/proc/8/fdinfo/*")),
        ])
        # --pid host: процесс 400 контейнеру виден, но ему не принадлежит.
        processes = {400: (0, "400", 1), 600: (0, "600", 30)}
        self.assertEqual(self.asked(processes, [600]), [("0:0", script("/proc/600/fdinfo/*"))])

    def test_nested_and_entering_processes(self):
        # 701 — Docker в Docker, 650 ещё не вошёл в пространство pid контейнера.
        processes = {700: (0, "700\t1", 10), 701: (0, "701\t9\t1", 20), 650: (0, "650", 30)}
        self.assertEqual(self.asked(processes, [650, 700, 701]),
                         [("0:0", 'grep -sH "^drm-" /proc/1/fdinfo/* /proc/9/fdinfo/*; true')])

    def test_finished_processes_are_not_asked(self):
        self.assertEqual(self.asked({}, [800]), [])

    def test_garbage_from_container_is_ignored(self):
        self.assertIsNone(collector.parse_fdinfo("pos:\t0\n"))
        text = ("drm-client-id:\t1\ndrm-engine-gfx:\t ns\ndrm-engine-x:\tNaN ns\n"
                "drm-memory-vram:\tmany MiB\ndrm-cycles-a:\t5\ndrm-engine-y:\t" + "9" * 5000 + " ns")
        parsed = collector.parse_fdinfo(text)
        self.assertEqual((parsed["engines"], parsed["memory"]), ({}, 0))

    def test_splits_grep_output_by_file(self):
        output = "/proc/1/fdinfo/3:drm-client-id:\t1\n/proc/1/fdinfo/4:drm-client-id:\t2\n"
        self.assertEqual(collector.split_grep(output),
                         ["drm-client-id:\t1", "drm-client-id:\t2"])


class RunTest(unittest.TestCase):
    def test_result_code_and_missing_command(self):
        self.assertEqual(util.run(["sh", "-c", "echo ok"]), "ok\n")
        self.assertIsNone(util.run(["sh", "-c", "echo ok; exit 1"]))
        self.assertEqual(util.run(["sh", "-c", "echo ok; exit 1"], any_code=True), "ok\n")
        self.assertIsNone(util.run(["/nonexistent"]))

    def test_endless_output_and_hang_are_stopped(self):
        started = time.monotonic()
        self.assertIsNone(util.run(["cat", "/dev/zero"], limit=100_000))
        self.assertIsNone(util.run(["sleep", "10"], timeout=0.2))
        self.assertLess(time.monotonic() - started, 3)


PMON = """# gpu         pid   type     sm    mem    enc    dec    jpg    ofa     fb   ccpm    command
# Idx           #    C/G      %      %      %      %      %      %     MB     MB    name
    0         10     C     40     10      -      -      -      -   1000      0    python
    0         11     C     20      1      -      -      -      -     24      0    python
    1         10     C      -      -      -      -      -      -    100      0    python
    1          -     -      -      -      -      -      -      -      -      -    -
"""


class DevicesTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.sys = Path(directory.name)

    def card(self, name, driver, files):
        device = self.sys / "devices" / name
        device.mkdir(parents=True)
        for path, text in files.items():
            write(device / path, text)
        (device / "driver").symlink_to(f"/sys/bus/pci/drivers/{driver}")
        node = self.sys / "class" / ("accel" if name.startswith("accel") else "drm") / name
        node.mkdir(parents=True)
        (node / "device").symlink_to(device)
        return node

    def test_nothing_found(self):
        found = devices.Devices(self.sys, devices.find_gpus)
        found.update(0.0)
        self.assertEqual(found.sample(0.0), {"load": None, "source": None, "problem": None})

    def test_amdgpu_and_connector_nodes(self):
        self.card("card1", "amdgpu", {"gpu_busy_percent": "37\n"})
        (self.sys / "class/drm/card1-DP-1").mkdir()
        found = devices.Devices(self.sys, devices.find_gpus)
        found.update(0.0)
        self.assertEqual(found.sample(0.0), {"load": 37, "source": "amdgpu", "problem": None})

    def test_sleeping_card_is_not_touched(self):
        self.card("card1", "amdgpu", {"power/runtime_status": "suspended\n", "gpu_busy_percent": "99"})
        with mock.patch.object(devices, "read_int") as read:
            self.assertEqual(devices.find_gpus(self.sys)[0].load(0.0), 0.0)
        read.assert_not_called()

    def test_intel_idle_time(self):
        i915 = self.card("card0", "i915", {})
        write(i915 / "gt/gt0/rc6_residency_ms", "1000")
        self.card("card1", "xe", {"tile0/gt0/gtidle/idle_residency_ms": "5000"})
        first, second = devices.find_gpus(self.sys)
        self.assertEqual((first.name, second.name), ("i915", "xe"))
        self.assertIsNone(first.load(10.0))
        write(i915 / "gt/gt0/rc6_residency_ms", "2500")
        self.assertEqual(first.load(12.0), 25.0)

    def test_intel_npu_busy_time(self):
        node = self.card("accel0", "intel_vpu", {"npu_busy_time_us": "0"})
        source = devices.find_npus(self.sys)[0]
        self.assertIsNone(source.load(1.0))
        write(node / "device/npu_busy_time_us", "500000")
        self.assertEqual(source.load(3.0), 25.0)

    def test_unknown_driver_is_explained(self):
        self.card("card0", "nouveau", {"drm/renderD128/dev": ""})
        self.card("card1", "virtio-pci", {"drm/renderD129/dev": ""})
        found = devices.Devices(self.sys, devices.find_gpus)
        found.update(0.0)
        result = found.sample(0.0)
        self.assertEqual((result["load"], result["source"]), (None, "nouveau"))
        self.assertIn("nouveau", result["problem"])

    def test_driver_loaded_later_is_found_and_counters_survive(self):
        found = devices.Devices(self.sys, devices.find_gpus)
        found.update(0.0)
        self.card("card1", "amdgpu", {"gpu_busy_percent": "5"})
        found.update(10.0)
        self.assertEqual(found.sources, [])
        found.update(31.0)
        source = found.sources[0]
        found.update(62.0)
        self.assertIs(found.sources[0], source)

    def test_nvidia_without_utility(self):
        (self.sys / "bus/pci/drivers/nvidia/0000:01:00.0").mkdir(parents=True)
        with mock.patch.object(devices.shutil, "which", return_value=None):
            source = devices.find_gpus(self.sys)[0]
        self.assertIsNone(source.load(0.0))
        self.assertIn("nvidia-smi", source.problem)

    def test_nvidia_output(self):
        self.assertEqual(devices.parse_nvidia_load("12\n[N/A]\n90\n"), 90)
        self.assertIsNone(devices.parse_nvidia_load(""))
        self.assertIsNone(devices.parse_pmon("Not supported"))
        write(self.sys / "10/cgroup", f"0::/system.slice/docker-{CID}.scope\n")
        write(self.sys / "11/cgroup", f"0::/system.slice/docker-{CID}.scope\n")
        usage = collector.nvidia_usage(devices.parse_pmon(PMON), self.sys)
        self.assertEqual(usage, {CID: (60, 1124 * 1024**2)})

    def test_background_query_does_not_block(self):
        slow = util.Background(lambda: time.sleep(0.2) or 5)
        self.assertIsNone(slow.latest())
        slow.thread.join()
        self.assertEqual(slow.latest(), 5)


class NpuTest(unittest.TestCase):
    @staticmethod
    def report(completions):
        contexts = [
            {"pid": str(pid), "context_id": "1", "command_completions": str(done)}
            for pid, done in completions.items()
        ]
        return {"devices": [{"aie_partitions": {"partitions": [{"hw_contexts": contexts}]}}]}

    def test_splits_load_between_containers(self):
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory)
            write(proc / "10/cgroup", f"0::/system.slice/docker-{CID}.scope\n")
            write(proc / "20/cgroup", "0::/user.slice\n")
            sampler = collector.NpuSampler(proc)
            reports = [self.report({10: 100, 20: 100}), self.report({10: 130, 20: 110})]
            with mock.patch.object(collector, "read_xrt", side_effect=reports):
                self.assertIsNone(sampler.shares())
                self.assertEqual(sampler.shares(), {CID: 0.75})

    def test_report_is_read_without_temporary_file(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / "xrt-smi"
            write(fake, '#!/bin/sh\nwhile [ "$1" != -o ]; do shift; done\necho \'{"devices": []}\' >"$2"\n')
            fake.chmod(0o755)
            with mock.patch.dict(os.environ, PATH=f"{directory}:{os.environ['PATH']}"):
                self.assertEqual(collector.read_xrt(), {"devices": []})

    def test_reads_npu_columns_from_gpu_metrics(self):
        data = bytearray(264)
        struct.pack_into("<HBB", data, 0, 264, 3, 0)
        struct.pack_into("<8H", data, 46, 10, 20, 30, 40, 10, 20, 30, 40)
        self.assertEqual(devices.parse_npu_metrics(bytes(data)), 25.0)
        data[2] = 2
        self.assertIsNone(devices.parse_npu_metrics(bytes(data)))


if __name__ == "__main__":
    unittest.main()

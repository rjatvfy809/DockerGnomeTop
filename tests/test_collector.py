import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1] / "extension/collector"))

import collector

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
        instance = collector.Collector(self.root, self.root, self.root / "npu.json")
        instance.cpus = 4
        self.assertIsNone(instance._cpu(CID, self.cgroup, 10.0))
        write(self.cgroup / "cpu.stat", "usage_usec 3000000\n")
        self.assertEqual(instance._cpu(CID, self.cgroup, 12.0), 25.0)


class AccessTest(unittest.TestCase):
    def test_devices_mounts_and_privileged(self):
        def access(devices=(), mounts=(), privileged=False):
            return collector.device_access({
                "HostConfig": {
                    "Privileged": privileged,
                    "Devices": [{"PathOnHost": d} for d in devices],
                },
                "Mounts": [{"Source": m} for m in mounts],
            })

        self.assertEqual(access(), (False, False))
        self.assertEqual(access(devices=["/dev/dri/renderD128"]), (True, False))
        self.assertEqual(access(devices=["/dev/accel/accel0"]), (False, True))
        self.assertEqual(access(mounts=["/dev"]), (True, True))
        self.assertEqual(access(privileged=True), (True, True))


FDINFO = """pos:\t0
drm-driver:\tamdgpu
drm-pdev:\t0000:63:00.0
drm-client-id:\t7
drm-engine-gfx:\t{gfx} ns
drm-engine-compute:\t{compute} ns
drm-memory-vram:\t1 MiB
drm-memory-gtt:\t2048 KiB
"""


class GpuTest(unittest.TestCase):
    def test_parses_fdinfo(self):
        client, engines, memory = collector.parse_fdinfo(FDINFO.format(gfx=5, compute=6))
        self.assertEqual(client, ("0000:63:00.0", "7"))
        self.assertEqual(engines, {"gfx": 5, "compute": 6})
        self.assertEqual(memory, 3 * 1024**2)
        self.assertIsNone(collector.parse_fdinfo("pos:\t0\n"))

    def test_load_is_busiest_engine(self):
        before = {"c": ({"gfx": 0, "compute": 0}, 0)}
        after = {"c": ({"gfx": 500_000_000, "compute": 100_000_000}, 0)}
        self.assertEqual(collector.engine_load(before, after, 2.0), 25.0)

    def test_duplicated_descriptors_count_once(self):
        sampler = collector.GpuSampler(Path("/nonexistent"))
        texts = [FDINFO.format(gfx=0, compute=0)] * 3
        with mock.patch.object(sampler, "_collect", return_value=texts):
            load, memory = sampler.sample(CID, Path("/nonexistent"), 1.0)
        self.assertIsNone(load)
        self.assertEqual(memory, 3 * 1024**2)

    def test_splits_grep_output_by_file(self):
        output = "/proc/1/fdinfo/3:drm-client-id:\t1\n/proc/1/fdinfo/4:drm-client-id:\t2\n"
        self.assertEqual(collector.split_grep(output),
                         ["drm-client-id:\t1", "drm-client-id:\t2"])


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
            sampler = collector.NpuSampler(proc, proc / "npu.json")
            reports = [self.report({10: 100, 20: 100}), self.report({10: 130, 20: 110})]
            with mock.patch.object(collector, "read_xrt", side_effect=reports):
                self.assertIsNone(sampler.shares())
                self.assertEqual(sampler.shares(), {CID: 0.75})

    def test_reads_npu_columns_from_gpu_metrics(self):
        data = bytearray(264)
        struct.pack_into("<HBB", data, 0, 264, 3, 0)
        struct.pack_into("<8H", data, 46, 10, 20, 30, 40, 10, 20, 30, 40)
        self.assertEqual(collector.parse_npu_metrics(bytes(data)), 25.0)
        data[2] = 2
        self.assertIsNone(collector.parse_npu_metrics(bytes(data)))


if __name__ == "__main__":
    unittest.main()

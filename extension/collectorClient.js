import Gio from 'gi://Gio';
import GLib from 'gi://GLib';

const RESTART_SECONDS = 5;

// Запускает сборщик отдельным процессом: чтение файлов и вызовы docker
// не должны задерживать GNOME Shell.
export class CollectorClient {
    constructor(script, onSample) {
        this._script = script;
        this._onSample = onSample;
        this._process = null;
        this._cancellable = null;
        this._restartId = 0;
    }

    start(interval) {
        this.stop();
        this._interval = interval;
        this._cancellable = new Gio.Cancellable();
        try {
            this._process = Gio.Subprocess.new(
                // -E и -s: модули берутся только из системы и каталога расширения.
                ['/usr/bin/python3', '-B', '-E', '-s', this._script, '--interval', String(interval)],
                Gio.SubprocessFlags.STDOUT_PIPE);
        } catch (error) {
            console.error(`Docker GNOME Top: сборщик не запустился: ${error.message}`);
            this._scheduleRestart();
            return;
        }
        const stream = new Gio.DataInputStream({
            base_stream: this._process.get_stdout_pipe(),
        });
        this._read(stream, this._cancellable);
    }

    stop() {
        if (this._restartId) {
            GLib.source_remove(this._restartId);
            this._restartId = 0;
        }
        this._cancellable?.cancel();
        this._cancellable = null;
        this._process?.force_exit();
        this._process = null;
    }

    _read(stream, cancellable) {
        stream.read_line_async(GLib.PRIORITY_DEFAULT, cancellable, (source, result) => {
            let line = null;
            try {
                [line] = source.read_line_finish_utf8(result);
            } catch (error) {
                if (!cancellable.is_cancelled())
                    console.error(`Docker GNOME Top: ${error.message}`);
            }
            if (cancellable.is_cancelled())
                return;
            if (line === null) {
                this._scheduleRestart();
                return;
            }
            try {
                this._onSample(JSON.parse(line));
            } catch (error) {
                console.error(`Docker GNOME Top: ${error.message}\n${error.stack}`);
            }
            this._read(source, cancellable);
        });
    }

    _scheduleRestart() {
        this._restartId = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, RESTART_SECONDS, () => {
            this._restartId = 0;
            this.start(this._interval);
            return GLib.SOURCE_REMOVE;
        });
    }
}

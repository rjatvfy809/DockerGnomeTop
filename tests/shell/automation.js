// Сценарий для `gnome-shell --automation-script`: наведение мышью и снимки экрана.
import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Shell from 'gi://Shell';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as Scripting from 'resource:///org/gnome/shell/ui/scripting.js';

export const METRICS = {};

const UUID = 'docker-gnome-top@rjatvfy809';
const ENABLED = 1;

function check(condition, what) {
    if (!condition)
        throw new Error(`DGT: не выполнено: ${what}`);
    console.log(`DGT: ok: ${what}`);
}

function screenshot(name) {
    const path = `${GLib.getenv('DGT_SHOTS')}/${name}.png`;
    const stream = Gio.File.new_for_path(path)
        .replace(null, false, Gio.FileCreateFlags.NONE, null);
    return new Promise((resolve, reject) => {
        new Shell.Screenshot().screenshot(false, stream, (source, result) => {
            try {
                source.screenshot_finish(result);
                stream.close(null);
                resolve();
            } catch (error) {
                reject(error);
            }
        });
    });
}

function center(actor) {
    const [x, y] = actor.get_transformed_position();
    const [width, height] = actor.get_transformed_size();
    return [x + width / 2, y + height / 2];
}

export async function run() {
    const warmup = Number(GLib.getenv('DGT_WARMUP') ?? 10);
    const seat = global.stage.context.get_backend().get_default_seat();
    const pointer = seat.create_virtual_device(Clutter.InputDeviceType.POINTER_DEVICE);
    // Первое движение нового устройства может потеряться, поэтому шлём два.
    const move = async (x, y) => {
        pointer.notify_absolute_motion(GLib.get_monotonic_time(), x - 1, y);
        await Scripting.sleep(200);
        pointer.notify_absolute_motion(GLib.get_monotonic_time(), x, y);
        await Scripting.sleep(900);
    };

    await Scripting.sleep(2000);
    Main.overview.hide();
    await Scripting.sleep(warmup * 1000);
    Main.overview.hide();
    await Scripting.sleep(1000);

    const extension = Main.extensionManager.lookup(UUID);
    check(extension?.state === ENABLED, `расширение включено ${extension?.error ?? ''}`);
    const instance = extension.stateObj;
    check(instance._history.latest !== null, 'сборщик присылает данные');
    check(instance._indicator.items.length === 4, 'четыре метрики в панели');
    await screenshot('panel');

    for (const item of instance._indicator.items) {
        const {key} = item.metric;
        if (!item.actor.visible)
            continue;
        await move(...center(item.actor));
        console.log(`DGT: target ${center(item.actor)} pointer ${global.get_pointer()} hover ${item.actor.hover} visible ${instance._popup.visible} opened ${instance._opened?.metric.key}`);
        check(instance._popup.visible && instance._opened === item, `наведение открывает ${key}`);
        await screenshot(`popup-${key}`);
    }

    await move(...center(instance._popup));
    check(instance._popup.visible, 'список не закрывается под указателем');
    await move(400, 700);
    check(!instance._popup.visible, 'список закрывается после ухода указателя');

    // Выключение (в том числе блокировка экрана) при открытом под указателем списке.
    await move(...center(instance._indicator.items[0].actor));
    await move(...center(instance._popup));
    check(instance._popup.visible, 'список открыт перед выключением');
    Main.extensionManager.disableExtension(UUID);
    await Scripting.sleep(1000);
    Main.extensionManager.enableExtension(UUID);
    await Scripting.sleep(2000);
    check(extension.state === ENABLED && !extension.error, 'блокировка при открытом списке');

    const settings = instance._settings;
    settings.set_int('graph-width', 64);
    settings.set_string('panel-box', 'left');
    settings.set_boolean('show-npu', false);
    settings.set_int('refresh-interval', 1);
    await Scripting.sleep(3000);
    check(instance._indicator.items.length === 3, 'настройки применяются на ходу');
    await screenshot('settings-changed');
    Main.extensionManager.openExtensionPrefs(UUID, '', {});
    await Scripting.sleep(5000);
    Main.overview.hide();
    await Scripting.sleep(1000);
    await screenshot('prefs');
    settings.reset('panel-box');
    settings.reset('show-npu');
    settings.reset('graph-width');

    Main.extensionManager.disableExtension(UUID);
    await Scripting.sleep(1000);
    check(extension.state !== ENABLED, 'расширение выключается');
    Main.extensionManager.enableExtension(UUID);
    await Scripting.sleep(3000);
    check(extension.state === ENABLED && !extension.error, 'расширение включается снова');
    console.log('DGT: passed');
}

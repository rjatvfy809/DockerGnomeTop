import GLib from 'gi://GLib';
import St from 'gi://St';

import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

import {CollectorClient} from './collectorClient.js';
import {METRICS} from './format.js';
import {History} from './history.js';
import {Indicator} from './indicator.js';
import {Popup} from './popup.js';

const OPEN_DELAY_MS = 120;
const CLOSE_DELAY_MS = 250;
const MARGIN = 8;

export default class DockerGnomeTopExtension extends Extension {
    enable() {
        this._settings = this.getSettings();
        this._history = new History();
        this._hoverId = 0;
        this._opened = null;

        this._popup = new Popup();
        this._popup.connectObject('notify::hover', () => this._onHover(), this);
        Main.layoutManager.addTopChrome(this._popup);
        Main.overview.connectObject('showing', () => this._closePopup(), this);
        this._createIndicator();

        this._client = new CollectorClient(
            `${this.path}/collector/collector.py`, sample => this._onSample(sample));
        this._client.start(this._settings.get_int('refresh-interval'));
        this._settings.connectObject('changed', (_, key) => this._onSettingChanged(key), this);
    }

    disable() {
        this._settings.disconnectObject(this);
        Main.overview.disconnectObject(this);
        this._popup.disconnectObject(this);
        this._client.stop();
        this._destroyIndicator();
        this._popup.destroy();
        this._popup = null;
        this._client = null;
        this._history = null;
        this._settings = null;
    }

    _createIndicator() {
        this._indicator = new Indicator({
            iconPath: `${this.path}/icons/docker.svg`,
            metrics: METRICS.filter(m => this._settings.get_boolean(`show-${m.key}`)),
            graphWidth: this._settings.get_int('graph-width'),
        });
        for (const item of this._indicator.items)
            item.actor.connect('notify::hover', () => this._onHover());
        const side = this._settings.get_string('panel-box');
        Main.panel.addToStatusArea(this.uuid, this._indicator, side === 'left' ? 1 : 0, side);
        this._refresh();
    }

    _destroyIndicator() {
        // Уничтожение под указателем вызывает _onHover: индикатора там уже быть не должно.
        const indicator = this._indicator;
        this._indicator = null;
        indicator.destroy();
        this._closePopup();
    }

    _onSettingChanged(key) {
        if (key === 'refresh-interval') {
            this._client.start(this._settings.get_int(key));
            return;
        }
        this._destroyIndicator();
        this._createIndicator();
    }

    // Пауза больше трёх интервалов — это разрыв на графике.
    get _maxGap() {
        return this._settings.get_int('refresh-interval') * 3;
    }

    _onSample(sample) {
        this._history.add(sample);
        this._refresh();
    }

    _refresh() {
        if (!this._history.latest)
            return;
        this._indicator.update(this._history, this._maxGap);
        if (this._opened && !this._opened.actor.visible)
            this._closePopup();
        if (this._opened)
            this._popup.update(this._history, this._opened.metric, this._maxGap);
    }

    _onHover() {
        this._cancelHover();
        if (!this._indicator)
            return;
        const item = this._indicator.items.find(i => i.actor.hover);
        if (item) {
            if (this._opened)
                this._openPopup(item);
            else
                this._later(OPEN_DELAY_MS, () => this._openPopup(item));
        } else if (!this._popup.hover) {
            this._later(CLOSE_DELAY_MS, () => this._closePopup());
        }
    }

    _later(delay, callback) {
        this._hoverId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, delay, () => {
            this._hoverId = 0;
            callback();
            return GLib.SOURCE_REMOVE;
        });
    }

    _cancelHover() {
        if (this._hoverId) {
            GLib.source_remove(this._hoverId);
            this._hoverId = 0;
        }
    }

    _openPopup(item) {
        if (!this._history.latest)
            return;
        this._opened = item;
        const monitor = Main.layoutManager.findMonitorForActor(item.actor);
        const scale = St.ThemeContext.get_for_stage(global.stage).scale_factor;
        this._popup.setMaxListHeight(Math.round(monitor.height * 0.5 / scale));
        this._popup.update(this._history, item.metric, this._maxGap);
        this._popup.show();

        const [x] = item.actor.get_transformed_position();
        const [itemWidth] = item.actor.get_transformed_size();
        const [, width] = this._popup.get_preferred_width(-1);
        const [, panelY] = Main.panel.get_transformed_position();
        const left = Math.min(x + itemWidth / 2 - width / 2,
            monitor.x + monitor.width - width - MARGIN);
        this._popup.set_position(
            Math.round(Math.max(left, monitor.x + MARGIN)),
            Math.round(panelY + Main.panel.height + MARGIN / 2));
    }

    _closePopup() {
        this._opened = null;
        // Скрытие под указателем само вызывает _onHover, поэтому таймер снимается после.
        this._popup.hide();
        this._cancelHover();
    }
}

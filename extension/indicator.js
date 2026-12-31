import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GObject from 'gi://GObject';
import St from 'gi://St';

import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';

import {formatValue, niceCeiling} from './format.js';
import {createGraph} from './graph.js';

const CENTER = Clutter.ActorAlign.CENTER;

function createItem(metric, graphWidth) {
    const actor = new St.BoxLayout({
        style_class: 'dgt-item',
        reactive: true,
        track_hover: true,
    });
    const text = new St.BoxLayout({
        orientation: Clutter.Orientation.VERTICAL,
        style_class: `dgt-item-text dgt-item-${metric.key}`,
        y_align: CENTER,
    });
    const name = new St.Label({text: metric.label, style_class: 'dgt-item-name'});
    name.style = `color: ${metric.color};`;
    name.x_align = Clutter.ActorAlign.END;
    const value = new St.Label({
        text: '—',
        style_class: 'dgt-item-value',
        x_align: Clutter.ActorAlign.END,
    });
    text.add_child(name);
    text.add_child(value);
    const graph = createGraph({style_class: 'dgt-item-graph', y_align: CENTER});
    graph.style = `width: ${graphWidth}px;`;
    actor.add_child(text);
    actor.add_child(graph);
    return {metric, actor, name, value, graph};
}

export const Indicator = GObject.registerClass(
class DockerTopIndicator extends PanelMenu.Button {
    _init({iconPath, metrics, graphWidth}) {
        super._init(0.5, 'Docker GNOME Top', true);
        this.add_style_class_name('dgt-indicator');
        const box = new St.BoxLayout({style_class: 'dgt-panel-box'});
        box.add_child(new St.Icon({
            gicon: Gio.icon_new_for_string(iconPath),
            style_class: 'dgt-icon',
            y_align: CENTER,
        }));
        this.items = metrics.map(metric => createItem(metric, graphWidth));
        for (const item of this.items)
            box.add_child(item.actor);
        this.add_child(box);
    }

    update(history, maxGap) {
        const {time, host} = history.latest;
        for (const {metric, actor, name, value, graph} of this.items) {
            const {series, whole} = history.summary(metric.key);
            // Метрика без устройства на этом компьютере не показывается.
            actor.visible = metric.key === 'ram' || metric.key === 'cpu' ||
                Boolean(host[`${metric.key}_source`]);
            name.text = whole ? `${metric.label} ПК` : metric.label;
            value.text = formatValue(metric.key, series.points.at(-1)[1]);
            graph.setData({
                series,
                now: time,
                ceiling: niceCeiling(metric.key, series.max()),
                color: metric.color,
                maxGap,
            });
        }
    }
});

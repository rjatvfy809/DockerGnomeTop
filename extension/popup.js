import Clutter from 'gi://Clutter';
import GObject from 'gi://GObject';
import Pango from 'gi://Pango';
import St from 'gi://St';

import {formatBytes, formatPercent, formatValue, niceCeiling} from './format.js';
import {createGraph} from './graph.js';

const VERTICAL = Clutter.Orientation.VERTICAL;
const ACCESS = {gpu: 'gpu_access', npu: 'npu_access'};
const DEVICE = {gpu: '--device /dev/dri или --gpus all', npu: '--device /dev/accel/accel0'};

function label(styleClass, params = {}) {
    const actor = new St.Label({style_class: styleClass, ...params});
    actor.clutter_text.ellipsize = Pango.EllipsizeMode.END;
    return actor;
}

function box(params, children) {
    const actor = new St.BoxLayout(params);
    for (const child of children)
        actor.add_child(child);
    return actor;
}

function createRow() {
    const name = label('dgt-row-name', {x_expand: true});
    const graph = createGraph({style_class: 'dgt-row-graph', y_align: Clutter.ActorAlign.CENTER});
    const value = label('dgt-row-value');
    value.clutter_text.x_align = Clutter.ActorAlign.END;
    const actor = box({style_class: 'dgt-row'}, [name, graph, value]);
    return {actor, name, graph, value};
}

function rowText(key, container) {
    const value = container[key];
    if (value === null)
        return 'нет данных';
    if (key === 'npu')
        return `≈ ${formatPercent(value)}`;
    if (key === 'gpu' && container.gpu_mem)
        return `${formatPercent(value)} · ${formatBytes(container.gpu_mem)}`;
    return formatValue(key, value);
}

function hostText(key, host) {
    if (key === 'ram')
        return `весь компьютер: ${formatBytes(host.ram)} из ${formatBytes(host.ram_total)}`;
    return `весь компьютер: ${formatPercent(host[key] ?? null)}`;
}

function footnote(key, host, shown, hidden, whole) {
    const notes = [];
    if (!shown && !hidden)
        notes.push('Нет запущенных контейнеров.');
    if (!host.docker_ok) {
        notes.push('Docker не отвечает: имена и устройства контейнеров неизвестны. ' +
            'Проверьте службу и группу docker.');
    } else if (hidden && whole) {
        notes.push('Устройство не проброшено ни одному контейнеру, поэтому показана загрузка ' +
            `всего компьютера. Дать доступ: docker run ${DEVICE[key]}`);
    } else if (hidden) {
        notes.push(`Устройство не проброшено контейнерам: ${hidden}.`);
    }
    if (ACCESS[key] && host[`${key}_source`]) {
        const problem = host[`${key}_problem`];
        notes.push(`Драйвер: ${host[`${key}_source`]}${problem ? ` — ${problem}` : ''}.`);
    }
    if (key === 'cpu')
        notes.push(`100% — все потоки процессора (${host.cpus}).`);
    if (key === 'npu' && shown)
        notes.push('≈ доля от общей загрузки по числу выполненных заданий.');
    return notes.join('\n');
}

export const Popup = GObject.registerClass(
class DockerTopPopup extends St.BoxLayout {
    _init() {
        super._init({
            style_class: 'dgt-popup',
            orientation: VERTICAL,
            reactive: true,
            track_hover: true,
            visible: false,
        });
        this._rows = new Map();
        this._title = label('dgt-title', {x_expand: true});
        this._value = label('dgt-value');
        this._subtitle = label('dgt-dim', {x_expand: true});
        this._host = label('dgt-dim');
        this._graph = createGraph({style_class: 'dgt-graph'});
        this._scale = label('dgt-dim', {x_expand: true, x_align: Clutter.ActorAlign.CENTER});
        this._list = new St.BoxLayout({orientation: VERTICAL, x_expand: true});
        this._scroll = new St.ScrollView({
            child: this._list,
            hscrollbar_policy: St.PolicyType.NEVER,
            overlay_scrollbars: true,
        });
        this._note = new St.Label({style_class: 'dgt-dim dgt-note'});
        this._note.clutter_text.line_wrap = true;

        this.add_child(box({}, [this._title, this._value]));
        this.add_child(box({}, [this._subtitle, this._host]));
        this.add_child(this._graph);
        this.add_child(box({}, [
            label('dgt-dim', {text: '−5 мин'}),
            this._scale,
            label('dgt-dim', {text: 'сейчас'}),
        ]));
        this.add_child(this._scroll);
        this.add_child(this._note);
    }

    setMaxListHeight(height) {
        this._scroll.style = `max-height: ${height}px;`;
    }

    update(history, metric, maxGap) {
        const {time, host, containers} = history.latest;
        const {key, color, title} = metric;
        const {series, whole} = history.summary(key);
        const ceiling = niceCeiling(key, series.max());
        this._title.text = `${whole ? 'Весь компьютер' : 'Docker'} · ${title}`;
        this._title.style = `color: ${color};`;
        this._value.text = formatValue(key, series.points.at(-1)[1]);
        this._subtitle.text = `контейнеров: ${containers.length}`;
        this._host.text = whole ? '' : hostText(key, host);
        this._scale.text = `шкала до ${formatValue(key, ceiling)}`;
        this._graph.setData({series, now: time, ceiling, color, maxGap, grid: true});

        const access = ACCESS[key];
        const rows = history.rows(key).filter(row => !access || row.container[access]);
        this._updateRows(rows, {key, color, time, maxGap});
        this._note.text = footnote(
            key, host, rows.length, containers.length - rows.length, whole);
        this._note.visible = this._note.text !== '';
    }

    _updateRows(rows, {key, color, time, maxGap}) {
        const present = new Set(rows.map(row => row.container.id));
        for (const [id, row] of this._rows) {
            if (!present.has(id)) {
                row.actor.destroy();
                this._rows.delete(id);
            }
        }
        // Общая шкала, чтобы мини-графики строк можно было сравнивать.
        const ceiling = niceCeiling(key, Math.max(0, ...rows.map(row => row.series.max())));
        rows.forEach(({container, series}, index) => {
            let row = this._rows.get(container.id);
            if (!row) {
                row = createRow();
                this._rows.set(container.id, row);
                this._list.add_child(row.actor);
            }
            this._list.set_child_at_index(row.actor, index);
            row.name.text = container.name;
            row.value.text = rowText(key, container);
            row.graph.setData({series, now: time, ceiling, color, maxGap});
        });
    }
});

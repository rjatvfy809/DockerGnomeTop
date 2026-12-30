import Adw from 'gi://Adw';
import Gio from 'gi://Gio';
import Gtk from 'gi://Gtk';

import {ExtensionPreferences} from 'resource:///org/gnome/Shell/Extensions/js/extensions/prefs.js';

import {METRICS} from './format.js';

const SIDES = [['left', 'Слева'], ['center', 'По центру'], ['right', 'Справа']];

function spinRow(settings, key, title, lower, upper, step) {
    const row = new Adw.SpinRow({
        title,
        adjustment: new Gtk.Adjustment({lower, upper, step_increment: step}),
    });
    settings.bind(key, row, 'value', Gio.SettingsBindFlags.DEFAULT);
    return row;
}

function sideRow(settings) {
    const row = new Adw.ComboRow({
        title: 'Место на верхней панели',
        model: Gtk.StringList.new(SIDES.map(([, title]) => title)),
        selected: SIDES.findIndex(([id]) => id === settings.get_string('panel-box')),
    });
    row.connect('notify::selected', () =>
        settings.set_string('panel-box', SIDES[row.selected][0]));
    return row;
}

export default class DockerGnomeTopPreferences extends ExtensionPreferences {
    fillPreferencesWindow(window) {
        const settings = this.getSettings();
        const page = new Adw.PreferencesPage();

        const general = new Adw.PreferencesGroup({title: 'Общие'});
        general.add(spinRow(settings, 'refresh-interval', 'Интервал обновления, с', 1, 5, 1));
        general.add(spinRow(settings, 'graph-width', 'Ширина графика в панели', 24, 120, 4));
        general.add(sideRow(settings));
        page.add(general);

        const metrics = new Adw.PreferencesGroup({title: 'Показывать'});
        for (const {key, label, title} of METRICS) {
            const row = new Adw.SwitchRow({title: `${label} — ${title.toLowerCase()}`});
            settings.bind(`show-${key}`, row, 'active', Gio.SettingsBindFlags.DEFAULT);
            metrics.add(row);
        }
        page.add(metrics);
        window.add(page);
    }
}

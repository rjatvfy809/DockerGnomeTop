import Cairo from 'cairo';
import St from 'gi://St';

import {WINDOW_SECONDS} from './history.js';

function rgb(hex) {
    return [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16) / 255);
}

// Участки без пропусков: null и долгая пауза разрывают линию.
function segments(points, maxGap) {
    const result = [];
    let current = [];
    let previous = null;
    for (const [time, value] of points) {
        const broken = value === null || (previous !== null && time - previous > maxGap);
        if (broken && current.length) {
            result.push(current);
            current = [];
        }
        if (value !== null)
            current.push([time, value]);
        previous = time;
    }
    if (current.length)
        result.push(current);
    return result;
}

function trace(cr, points) {
    points.forEach(([x, y], i) => i ? cr.lineTo(x, y) : cr.moveTo(x, y));
}

function drawArea(cr, height, points, color) {
    const [r, g, b] = color;
    const gradient = new Cairo.LinearGradient(0, 0, 0, height);
    gradient.addColorStopRGBA(0, r, g, b, 0.60);
    gradient.addColorStopRGBA(1, r, g, b, 0.08);
    trace(cr, points);
    cr.lineTo(points.at(-1)[0], height);
    cr.lineTo(points[0][0], height);
    cr.closePath();
    cr.setSource(gradient);
    cr.fill();
    trace(cr, points);
    cr.setSourceRGBA(r, g, b, 1);
    cr.stroke();
}

function drawFrame(cr, width, height, scale, grid) {
    cr.setSourceRGBA(1, 1, 1, 0.07);
    const radius = 4 * scale;
    cr.arc(width - radius, radius, radius, -Math.PI / 2, 0);
    cr.arc(width - radius, height - radius, radius, 0, Math.PI / 2);
    cr.arc(radius, height - radius, radius, Math.PI / 2, Math.PI);
    cr.arc(radius, radius, radius, Math.PI, 3 * Math.PI / 2);
    cr.closePath();
    cr.fillPreserve();
    cr.clip();
    if (!grid)
        return;
    cr.setSourceRGBA(1, 1, 1, 0.08);
    cr.setLineWidth(scale);
    for (let i = 1; i < 4; i++) {
        cr.moveTo(0, Math.round(height * i / 4));
        cr.lineTo(width, Math.round(height * i / 4));
    }
    // Вертикали отмечают минуты.
    for (let i = 1; i < 5; i++) {
        cr.moveTo(Math.round(width * i / 5), 0);
        cr.lineTo(Math.round(width * i / 5), height);
    }
    cr.stroke();
}

// options: {series, now, ceiling, color, maxGap, grid}
function draw(area, {series, now, ceiling, color, maxGap, grid}) {
    const cr = area.get_context();
    const [width, height] = area.get_surface_size();
    const scale = St.ThemeContext.get_for_stage(global.stage).scale_factor;
    drawFrame(cr, width, height, scale, grid);

    const toPixel = ([time, value]) => [
        (time - now + WINDOW_SECONDS) / WINDOW_SECONDS * width,
        height - Math.min(1, value / ceiling) * (height - 2 * scale) - scale,
    ];
    cr.setLineWidth(1.3 * scale);
    cr.setLineJoin(Cairo.LineJoin.ROUND);
    for (const part of segments(series?.points ?? [], maxGap))
        drawArea(cr, height, part.map(toPixel), rgb(color));
    cr.$dispose();
}

// Виджет графика; setData() задаёт данные и перерисовывает его.
export function createGraph(params = {}) {
    const area = new St.DrawingArea(params);
    let data = null;
    area.connect('repaint', () => {
        if (data)
            draw(area, data);
    });
    area.setData = value => {
        data = value;
        area.queue_repaint();
    };
    return area;
}

#!/usr/bin/env node
'use strict';
/*
 * update_chart.js — sync the `chart` table from a raw Arcaea song JSON.
 *
 * Usage:
 *   node tools/update_chart.js <db-path> <json-url> [--rename] [--dry-run]
 *
 *   <db-path>   path to arcaea_database.db
 *   <json-url>  raw JSON URL (array of per-difficulty chart rows)
 *   --rename    also overwrite local song names with the JSON name
 *   --dry-run   report only, write nothing
 *
 * Behaviour (idempotent):
 *   - new song_id  -> insert with all five ratings (-1 when absent)
 *   - existing     -> ratings are synced to the JSON (JSON wins)
 *   - name mismatch is reported; applied only with --rename
 * rating_class 0..4 maps to rating_pst/prs/ftr/byd/etr.
 */

const { DatabaseSync } = require('node:sqlite');

const COLS = ['rating_pst', 'rating_prs', 'rating_ftr', 'rating_byn', 'rating_etr'];

function parseArgs(argv) {
    const pos = [];
    const flags = {};
    for (const a of argv) {
        if (a.startsWith('--')) {
            const i = a.indexOf('=');
            if (i < 0) flags[a.slice(2)] = true;
            else flags[a.slice(2, i)] = a.slice(i + 1);
        } else pos.push(a);
    }
    return { pos, flags };
}

async function fetchSongs(url) {
    const res = await fetch(url);
    if (!res.ok) throw new Error(`fetch failed: HTTP ${res.status} for ${url}`);
    const rows = await res.json();
    if (!Array.isArray(rows)) throw new Error('JSON root must be an array');
    const songs = new Map();
    for (const r of rows) {
        if (!r || typeof r.song_id !== 'string' || !r.song_id) continue;
        let s = songs.get(r.song_id);
        if (!s) {
            s = { id: r.song_id, name: null, ratings: [-1, -1, -1, -1, -1], has: [false, false, false, false, false] };
            songs.set(r.song_id, s);
        }
        const cl = Number(r.rating_class);
        if (cl >= 0 && cl <= 4 && Number.isFinite(Number(r.rating))) {
            s.ratings[cl] = Math.round(Number(r.rating));
            s.has[cl] = true;
        }
        const nm = String(r.name_en || r.name_jp || '').trim();
        if (nm && !s.name) s.name = nm;
    }
    return songs;
}

function main() {
    const { pos, flags } = parseArgs(process.argv.slice(2));
    const [dbPath, url] = pos;
    if (!dbPath || !url) {
        console.error('usage: node tools/update_chart.js <db-path> <json-url> [--rename] [--dry-run]');
        process.exit(2);
    }
    const dryRun = !!flags['dry-run'];
    const rename = !!flags.rename;

    return fetchSongs(url).then((songs) => {
        const db = new DatabaseSync(dbPath);
        const sel = db.prepare(
            'select name, rating_pst, rating_prs, rating_ftr, rating_byn, rating_etr from chart where song_id = ?');
        const ins = db.prepare(
            'insert into chart (song_id, name, rating_pst, rating_prs, rating_ftr, rating_byn, rating_etr) values (?,?,?,?,?,?,?)');
        const upd = db.prepare(
            'update chart set rating_pst=?, rating_prs=?, rating_ftr=?, rating_byn=?, rating_etr=?, name=? where song_id=?');

        let inserted = 0, ratingChanged = 0, renamed = 0;
        const nameMismatch = [];

        db.exec('BEGIN');
        try {
            for (const s of songs.values()) {
                const cur = sel.get(s.id);
                if (!cur) {
                    if (!dryRun) ins.run(s.id, s.name, ...s.ratings);
                    inserted++;
                    continue;
                }
                const curRatings = [cur.rating_pst, cur.rating_prs, cur.rating_ftr,
                    cur.rating_byn, cur.rating_etr];
                // only sync difficulties the JSON actually provides; keep local value otherwise
                const merged = s.ratings.map((v, i) => (s.has[i] ? v : curRatings[i]));
                const rDiff = curRatings.some((v, i) => v !== merged[i]);
                const nDiff = s.name !== null && cur.name.trim() !== s.name;
                if (rDiff) ratingChanged++;
                if (nDiff) nameMismatch.push({ id: s.id, local: cur.name, json: s.name });
                if (!dryRun && (rDiff || (rename && nDiff))) {
                    if (rename && nDiff) renamed++;
                    upd.run(...merged, nDiff && rename ? s.name : cur.name, s.id);
                }
            }
            db.exec('COMMIT');
        } catch (e) {
            db.exec('ROLLBACK');
            throw e;
        }
        db.close();

        console.log(`source rows songs: ${songs.size}`);
        console.log(`inserted: ${inserted}`);
        console.log(`rating updated: ${ratingChanged}`);
        console.log(`name mismatch: ${nameMismatch.length}${rename ? ` (renamed: ${renamed})` : ' (use --rename to apply)'}`);
        for (const m of nameMismatch) console.log(`  ${m.id}: local "${m.local}" vs json "${m.json}"`);
        if (dryRun) console.log('dry-run: nothing written');
    });
}

main().catch((e) => { console.error(e.message); process.exit(1); });
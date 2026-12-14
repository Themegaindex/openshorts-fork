import { useEffect, useRef, useState } from 'react';
import { AlertTriangle, ArrowRight, Check, Clock3, Film, FolderOpen, HardDrive, Loader2, Pin, PinOff, RefreshCw, Trash2, X } from 'lucide-react';
import { getApiUrl } from '../config';

const bytes = value => {
    const unit = value >= 1e9 ? 'GB' : 'MB';
    return (value / (unit === 'GB' ? 1e9 : 1e6)).toLocaleString('de-DE', { maximumFractionDigits: 2 }) + ' ' + unit;
};
const date = value => new Date(value * 1000).toLocaleString('de-DE', { day: '2-digit', month: '2-digit', year: 'numeric', hour: '2-digit', minute: '2-digit' });
const states = { queued: 'Warteschlange', processing: 'In Arbeit', stalled: 'Unterbrochen', failed: 'Fehlgeschlagen', completed: 'Fertig' };
const periods = [[1, '24 Stunden'], [3, '3 Tage'], [7, '7 Tage'], [30, '30 Tage']];

function lifetime(row, now) {
    if (row.damaged) return 'Löschung pausiert';
    if (row.pinned) return 'Angepinnt';
    if (!row.expires) return 'In Arbeit';
    const minutes = Math.ceil((row.expires - now) / 60);
    if (minutes <= 0) return 'Löschung steht an';
    if (minutes < 60) return 'Noch ' + minutes + ' Min.';
    if (minutes < 1440) return 'Noch ' + Math.floor(minutes / 60) + ' Std. ' + minutes % 60 + ' Min.';
    return 'Noch ' + Math.floor(minutes / 1440) + ' T. ' + Math.floor((minutes % 1440) / 60) + ' Std.';
}

function Storage({ storage }) {
    const part = n => (100 * n / Math.max(1, storage.total_bytes)) + '%';
    return (
        <section className="mb-8 rounded-2xl border border-white/10 bg-[#15171c] p-5 sm:p-6" aria-label="Speicherübersicht">
            <div className="flex flex-wrap items-center justify-between gap-3">
                <div className="flex items-center gap-3 text-zinc-300">
                    <HardDrive size={19} className="text-sky-300" />
                    <p className="text-sm"><strong className="text-lg text-white tabular-nums">{bytes(storage.project_bytes)}</strong> in Projekten</p>
                </div>
                <p className="text-sm tabular-nums text-zinc-400"><strong className="text-white">{bytes(storage.free_bytes)} frei</strong> von {bytes(storage.total_bytes)}</p>
            </div>
            <div className="mb-3 mt-4 flex h-2.5 overflow-hidden rounded-full bg-white/5">
                <div className="bg-sky-400" style={{ width: part(storage.project_bytes), minWidth: storage.project_bytes ? 3 : 0 }} />
                <div className="bg-slate-500" style={{ width: part(Math.max(0, storage.used_bytes - storage.project_bytes)) }} />
            </div>
            <p className="text-xs text-zinc-400">Laufwerk insgesamt mit {bytes(storage.used_bytes)} belegt</p>
        </section>
    );
}

function RemoveDialog({ row, target, onClose, onConfirm, pending }) {
    const ref = useRef(null);
    const all = target === 'project';
    useEffect(() => {
        const dialog = ref.current;
        dialog.showModal();
        return () => dialog.close();
    }, []);
    return (
        <dialog ref={ref} aria-labelledby="remove-title"
            onCancel={e => { e.preventDefault(); if (!pending) onClose(); }}
            className="m-auto w-[min(92vw,460px)] rounded-2xl border border-white/10 bg-[#16171a] p-6 text-white shadow-2xl backdrop:bg-black/75 backdrop:backdrop-blur-sm">
            <div className="flex items-center justify-between">
                <AlertTriangle className="text-amber-300" />
                <button aria-label="Schließen" disabled={pending} onClick={onClose}><X size={18}/></button>
            </div>
            <h3 id="remove-title" className="mt-4 text-xl font-bold">{all ? 'Projekt endgültig löschen?' : 'Lokale Originaldatei löschen?'}</h3>
            <p className="mt-3 break-words text-sm font-medium">{row.title}</p>
            <p className="mt-2 text-sm leading-relaxed text-zinc-300">
                {all ? 'Alle lokalen Projektdateien, einschließlich Original, Long Videos, Shorts, Transkript und Untertiteln, werden dauerhaft gelöscht.' :
                    'Die fertigen Videos, Untertitel und das Transkript bleiben erhalten. Aus dem gesamten Original oder ungenutzten Szenen kannst du danach keine neuen Shorts mehr erstellen.'}
            </p>
            <p className="mt-3 text-sm text-zinc-400">Du gibst etwa {bytes(all ? row.bytes : row.original_bytes)} frei. Dies lässt sich nicht rückgängig machen.</p>
            <div className="mt-6 flex flex-wrap justify-end gap-3">
                <button autoFocus disabled={pending} onClick={onClose} className="btn-secondary px-4 py-2 text-sm">Abbrechen</button>
                <button disabled={pending} onClick={onConfirm} className="rounded-xl bg-red-500 px-4 py-2 text-sm font-bold text-white disabled:opacity-50">
                    {all ? 'Projekt löschen' : 'Original löschen'}
                </button>
            </div>
        </dialog>
    );
}

export default function ProjectLibrary({ library, onOpen, onRemoved, onNew, switchingBlocked, currentId }) {
    const { projects, storage, pending, refresh, now, change } = library;
    const [confirm, setConfirm] = useState(null);
    const [message, setMessage] = useState('');
    const [error, setError] = useState('');
    const mounted = useRef(false);
    useEffect(() => {
        mounted.current = true;
        return () => { mounted.current = false; };
    }, []);

    async function perform(row, action, options) {
        setError('');
        setMessage('');
        try {
            const data = await change(row.id, action, options);
            if (action === 'open' && mounted.current) onOpen(data);
            if (action === 'remove') {
                onRemoved(row.id, options.target);
                setMessage(options.target === 'project' ? 'Projekt gelöscht.' : 'Lokales Original entfernt. Deine fertigen Videos sind weiterhin verfügbar.');
            }
            if (action === 'settings') setMessage(options.days ? 'Aufbewahrung gespeichert.' : options.pinned ? 'Projekt bleibt gespeichert.' : 'Fixierung aufgehoben. Die Frist beginnt jetzt neu.');
        } catch (e) {
            setError(e.message);
        } finally {
            setConfirm(null);
        }
    }

    return (
        <div className="h-full overflow-y-auto custom-scrollbar">
            <div className="mx-auto max-w-6xl px-4 py-6 sm:px-8 lg:py-10">
                <div className="mb-6 flex flex-wrap items-center justify-between gap-3">
                    <div>
                        <h1 className="text-2xl font-bold tracking-tight sm:text-3xl">Meine Projekte</h1>
                        <p className="mt-1 text-sm text-zinc-400">Gespeichert auf diesem Gerät</p>
                    </div>
                    <div className="flex items-center gap-2">
                        <button title="Aktualisieren" aria-label="Aktualisieren" onClick={refresh} className="btn-secondary p-2.5"><RefreshCw size={17} /></button>
                        <button onClick={onNew} disabled={switchingBlocked || !!pending} className="btn-primary px-4 py-2.5 text-sm">Neues Projekt</button>
                    </div>
                </div>
                {storage && <Storage storage={storage} />}
                {(error || library.error) && <p role="alert" className="mb-4 text-sm text-red-300">{error || library.error}</p>}
                {message && <p role="status" className="mb-4 flex items-center gap-2 text-sm text-emerald-300"><Check size={16} />{message}</p>}
                {!storage && !library.error && <Loader2 className="mx-auto animate-spin text-sky-300" />}
                {storage && !projects.length && <div className="py-16 text-center text-zinc-400"><FolderOpen className="mx-auto mb-4" size={38} />Hier erscheinen deine lokal gespeicherten Projekte.</div>}
                {projects.length > 0 && (
                    <div className="mb-4">
                        <h2 className="text-lg font-semibold">Projekte <span className="ml-1 text-sm text-zinc-400">{projects.length}</span></h2>
                        <p className="mt-1 text-xs leading-relaxed text-zinc-400">Weiterbearbeiten startet die Frist neu. Angepinnte Projekte bleiben bis zum Lösen der Fixierung erhalten.</p>
                    </div>
                )}
                {projects.map(row => {
                    const warning = row.expires && row.expires - now <= 7200;
                    const disabled = !!pending || row.damaged;
                    const openDisabled = !!pending || (switchingBlocked && currentId !== row.id);
                    const days = row.seconds / 86400;
                    const PinIcon = row.pinned ? PinOff : Pin;
                    const label = row.pinned ? 'Fixierung aufheben' : 'Anpinnen';
                    return (
                        <article key={row.id} className="mb-4 rounded-2xl border border-white/10 bg-surface p-4 sm:p-5">
                            <div className="flex flex-col gap-5 md:flex-row">
                                <div className="relative aspect-video w-full shrink-0 self-start overflow-hidden rounded-xl bg-black md:w-48 xl:w-60">
                                    {row.preview ? <video preload="metadata" playsInline muted aria-hidden="true"
                                        src={getApiUrl(row.preview) + '#t=0.1'} className="size-full object-contain" /> :
                                        <Film className="absolute inset-0 m-auto text-zinc-600" size={30} />}
                                    <span className="absolute bottom-2 left-2 rounded-md bg-black/80 px-2 py-1 text-xs text-zinc-100">{states[row.status] || row.status}</span>
                                </div>
                                <div className="min-w-0 flex-1">
                                    <div className="flex items-start gap-3">
                                        <h3 className="min-w-0 flex-1 break-words text-base font-semibold leading-snug sm:text-lg">{row.title}</h3>
                                        <button onClick={() => perform(row, 'settings', { pinned: !row.pinned })} disabled={disabled}
                                            className="flex items-center gap-1.5 rounded-lg border border-white/10 p-2 text-xs text-zinc-300 hover:bg-white/10 aria-pressed:border-sky-400/40 aria-pressed:bg-sky-400/10 aria-pressed:text-sky-300"
                                            aria-label={label} aria-pressed={row.pinned} title={label}>
                                            <PinIcon size={16} /><span className="hidden xl:inline">{row.pinned ? 'Angepinnt' : label}</span>
                                        </button>
                                    </div>
                                    <p className="mt-1 text-xs leading-relaxed text-zinc-400">
                                        {row.longs > 0 && (row.longs + (row.longs === 1 ? ' Long Video · ' : ' Long Videos · '))}
                                        {row.shorts} {row.shorts === 1 ? 'Short' : 'Shorts'} · {bytes(row.bytes)} · Zuletzt aktiv am {date(row.activity)}
                                    </p>
                                    <div className="mt-4 flex flex-wrap items-center gap-3">
                                        <label className="flex flex-wrap items-center gap-2 text-xs text-zinc-400">
                                            Aufbewahrung
                                            <select aria-label="Aufbewahrung" value={days} disabled={disabled}
                                                className="cursor-pointer rounded-lg border border-white/15 bg-[#202127] px-2 py-2 text-sm text-white"
                                                onChange={e => perform(row, 'settings', { days: Number(e.target.value) })}>
                                                {!periods.some(([d]) => d === days) && <option value={days}>Servervorgabe</option>}
                                                {periods.map(([d, name]) => <option key={d} value={d}>{name}</option>)}
                                            </select>
                                        </label>
                                        <div className={warning ? 'text-xs text-amber-300' : 'text-xs text-zinc-400'}>
                                            <div className="flex items-center gap-1.5"><Clock3 size={14} />{lifetime(row, now)}</div>
                                            {row.expires && <p className="mt-1">Löschung ab {date(row.expires)}</p>}
                                        </div>
                                    </div>
                                </div>
                            </div>
                            {warning && <p role="alert" className="mt-4 flex items-center gap-2 rounded-lg bg-amber-400/10 p-3 text-sm text-amber-200">
                                <AlertTriangle size={17} className="shrink-0"/>Die automatische Löschung steht bevor. Pinne das Projekt an, um es zu behalten.</p>}
                            <div className="mt-4 flex flex-wrap items-center gap-3 border-t border-white/10 pt-4">
                                {row.original_bytes > 0 && <button className="text-xs text-zinc-400 hover:text-white" disabled={disabled || row.busy}
                                    onClick={() => setConfirm({ row, target: 'original' })}>Speicher optimieren · {bytes(row.original_bytes)}</button>}
                                <button onClick={() => setConfirm({ row, target: 'project' })} title={row.pinned ? 'Zum Löschen zuerst die Fixierung aufheben' : 'Projekt löschen'}
                                    className="flex items-center gap-1.5 text-xs text-zinc-400 hover:text-red-300 disabled:opacity-40" disabled={disabled || row.pinned || row.busy}>
                                    <Trash2 size={14} /> Löschen
                                </button>
                                <button disabled={openDisabled} onClick={() => perform(row, 'open')} className="btn-primary ml-auto flex w-full items-center justify-center gap-2 px-4 py-2.5 text-sm sm:w-auto">
                                    {row.busy ? 'Zum Auftrag' : 'Weiterbearbeiten'} <ArrowRight size={15} />
                                </button>
                            </div>
                        </article>
                    );
                })}
            </div>
            {confirm && <RemoveDialog {...confirm} pending={!!pending} onClose={() => setConfirm(null)}
                onConfirm={() => perform(confirm.row, 'remove', { target: confirm.target, activity: confirm.row.activity })} />}
        </div>
    );
}

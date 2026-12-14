import { Fragment, useEffect, useRef, useState } from 'react';
import { ArrowRight, Check, Clapperboard, Download, Film, Loader2, Scissors, SlidersHorizontal, Sparkles, X } from 'lucide-react';
import { getApiUrl } from '../config';
import { readApiError } from '../apiError';
import { subtitleOptions } from '../captions/subtitleRequest';
import { batchBusy as busy } from '../useShortBatches';
import ResultCard from './ResultCard';
import SubtitleModal from './SubtitleModal';

const sources = [
    ['original', 'Gesamtes Original', 'Auch Szenen außerhalb des Long Videos', Film],
    ['long', 'Fertiges Long Video', 'Nur Momente aus deinem Schnitt', Clapperboard],
    ['unused', 'Ungenutzte Szenen', 'Ohne Long Video und bisherige Shorts', Scissors],
];
const styleName = id => window.OpenShortsCaptions.presets[id]?.label || ({
    custom: 'Individuell', neon_sweep: 'Neon Sweep', neon_tube: 'Neon Tube', rainbow_word: 'Rainbow Word',
})[id];

function timeLabel(seconds) {
    if (!seconds) return '';
    const n = Math.round(seconds);
    return [Math.floor(n / 60), String(n % 60).padStart(2, '0')].join(':');
}

function Options({ title, options, value, onChange }) {
    return (
        <fieldset>
            <legend className="mb-2 text-sm font-medium text-zinc-200">{title}</legend>
            <div className="flex rounded-xl border border-white/10 bg-black/30 p-1">
                {options.map(([id, label, disabled]) => (
                    <button key={id ?? 'auto'} type="button" disabled={disabled} aria-pressed={id === value}
                        onClick={() => onChange(id)}
                        className="flex-1 rounded-lg px-1 py-2 text-xs font-medium text-zinc-400 hover:text-white disabled:opacity-35 disabled:cursor-not-allowed aria-pressed:bg-sky-400/15 aria-pressed:text-sky-300 transition-colors">
                        {label}
                    </button>
                ))}
            </div>
        </fieldset>
    );
}

function ShortsDialog({ info, clip, onClose, onCreate }) {
    const ref = useRef(null);
    const [source, setSource] = useState(info.original ? 'original' : 'long');
    const [count, setCount] = useState(3);
    const [length, setLength] = useState('auto');
    const [layout, setLayout] = useState('smart');
    const [captions, setCaptions] = useState(info.preset ? 'inherit' : 'none');
    const [style, setStyle] = useState(null);
    const [editing, setEditing] = useState(false);
    const [sending, setSending] = useState(false);
    const [error, setError] = useState('');
    const available = source === 'long' ? info.long : info.original;
    const label = count === 1 ? '1 Short erstellen' : count ? 'Bis zu ' + count + ' Shorts erstellen' : 'Shorts erstellen';

    useEffect(() => {
        const dialog = ref.current;
        dialog.showModal();
        return () => dialog.close();
    }, []);

    async function submit() {
        if (sending) return;
        setSending(true);
        setError('');
        try {
            await onCreate({ source, count, length, layout, captions,
                style: captions === 'custom' ? subtitleOptions(style) : undefined });
        } catch (e) {
            setError(e.message);
            setSending(false);
        }
    }

    return (
        <dialog ref={ref} aria-label="Shorts erstellen"
            onCancel={e => {
                e.preventDefault();
                if (editing) setEditing(false);
                else if (!sending) onClose();
            }}
            className={editing ? 'm-auto size-full max-h-none max-w-none bg-transparent text-white' :
                'm-auto w-[min(94vw,540px)] max-h-[92dvh] rounded-2xl bg-[#141417] text-white shadow-2xl border border-white/10 backdrop:bg-black/75 backdrop:backdrop-blur-sm custom-scrollbar'}>
            {editing ? (
                <SubtitleModal isOpen chooseOnly videoUrl={getApiUrl(info.preview_url || clip.video_url)}
                    onClose={() => setEditing(false)}
                    onGenerate={next => { setStyle(next); setCaptions('custom'); setEditing(false); }} />
            ) : (
                <>
                    <header className="flex items-center gap-3 px-5 pt-5 sm:px-7">
                        <div className="rounded-xl bg-sky-400/10 p-2.5 text-sky-300"><Scissors size={21} /></div>
                        <h2 className="text-xl font-bold tracking-tight">Shorts erstellen</h2>
                        <span className="rounded border border-white/10 px-1.5 py-0.5 text-[11px] text-zinc-400">9:16</span>
                        <button aria-label="Schließen" disabled={sending} className="ml-auto p-2 text-zinc-400 hover:text-white" onClick={onClose}><X size={19} /></button>
                    </header>
                    <div className="space-y-4 p-5 sm:px-7">
                        <fieldset>
                            <legend className="mb-2 text-sm font-medium text-zinc-200">Videoquelle</legend>
                            <div className="space-y-1.5">
                                {sources.map(([id, title, hint, Icon]) => {
                                    const ok = id === 'long' ? info.long : info.original;
                                    return (
                                        <button key={id} type="button" disabled={!ok} aria-pressed={source === id}
                                            onClick={() => setSource(id)}
                                            className="flex w-full items-center gap-3 rounded-xl border border-white/10 px-3 py-2.5 text-left hover:bg-white/5 aria-pressed:border-sky-400/60 aria-pressed:bg-sky-400/[0.07] disabled:opacity-45">
                                            <Icon size={18} className={source === id ? 'text-sky-300' : 'text-zinc-400'} />
                                            <span className="flex-1">
                                                <span className="block text-sm font-semibold">{title}</span>
                                                <span className="block text-xs text-zinc-400">{ok ? hint : 'Quelle nicht mehr verfügbar'}</span>
                                            </span>
                                            <span className="text-xs tabular-nums text-zinc-400">{id === 'unused' ? '' : timeLabel(id === 'long' ? clip.duration : info.duration)}</span>
                                            <span className="grid size-4 shrink-0 place-items-center rounded-full border border-white/20">
                                                {id === source && <Check size={16} className="rounded-full bg-sky-300 p-0.5 text-black" strokeWidth={3} />}
                                            </span>
                                        </button>
                                    );
                                })}
                            </div>
                        </fieldset>
                        <Options title="Anzahl" options={[[1, '1'], [3, '3'], [5, '5'], [10, '10'], [null, 'Auto']]} value={count} onChange={setCount} />
                        <Options title="Länge pro Short" options={[['15-30', '15–30 s'], ['30-60', '30–60 s'], ['auto', 'Auto']]} value={length} onChange={setLength} />
                        <div>
                            <Options title="Bildausschnitt" options={[['smart', 'Auto'], ['zoom', 'Sprecher'], ['split', 'Split Screen']]} value={layout} onChange={setLayout} />
                            {layout === 'split' && <p className="mt-2 text-xs text-zinc-400">Zwei Personen übereinander, sobald beide gut erkennbar sind.</p>}
                        </div>
                        <div>
                            <Options title="Untertitel" value={captions}
                                options={[['inherit', 'Übernehmen', !info.preset], ['custom', 'Neuer Stil'], ['none', 'Ohne']]}
                                onChange={id => id === 'custom' ? setEditing(true) : setCaptions(id)} />
                            {captions === 'custom' ? (
                                <button onClick={() => setEditing(true)} className="mt-2 flex items-center gap-2 text-xs font-medium text-sky-300">
                                    <SlidersHorizontal size={13} /> {styleName(style.preset)} bearbeiten
                                </button>
                            ) : captions === 'inherit' && (
                                <p className="mt-2 text-xs text-zinc-400">{styleName(info.preset)} wird für das Hochformat angepasst.</p>
                            )}
                        </div>
                        {error && <p role="alert" className="text-sm text-red-300">{error}</p>}
                    </div>
                    <footer className="sticky bottom-0 border-t border-white/10 bg-[#141417] px-5 py-4 sm:px-7">
                        <button onClick={submit} disabled={!available || sending || info.batches.some(busy)}
                            className="flex w-full items-center justify-center gap-2 rounded-xl bg-sky-300 p-3 text-sm font-bold text-slate-950 transition-colors hover:bg-sky-200 disabled:opacity-50">
                            {sending ? <Loader2 className="animate-spin" size={18} /> : <Sparkles size={16} />} {label}
                            <ArrowRight size={16} />
                        </button>
                        <p className="mt-2 text-center text-[11px] text-zinc-400">Gemini nutzt das gespeicherte Transkript. Dein Long Video bleibt erhalten.</p>
                    </footer>
                </>
            )}
        </dialog>
    );
}

export default function LongVideoResult({ shortBatches, ...props }) {
    const { index, clip, geminiApiKey } = props;
    const { groups, refresh, active: creating } = shortBatches;
    const info = groups[index];
    const [open, setOpen] = useState(false);
    const [error, setError] = useState('');

    async function create(options) {
        await shortBatches.create(index, options, geminiApiKey);
        setOpen(false);
    }

    async function cancel(id) {
        try {
            const response = await fetch(getApiUrl('/api/jobs/' + id + '/cancel'), { method: 'POST' });
            if (!response.ok) throw new Error(await readApiError(response));
            refresh();
        } catch (e) {
            setError(e.message);
        }
    }

    const batches = info?.batches || [];
    const action = (
        <button disabled={creating || !info} onClick={() => setOpen(true)}
            className="col-span-2 flex items-center justify-center gap-2 rounded-lg bg-sky-300 px-3 py-2.5 text-xs font-bold text-slate-950 transition-colors hover:bg-sky-200 disabled:opacity-60 sm:col-span-1">
            {creating ? <Loader2 className="animate-spin" size={15} /> : <Scissors size={15} />}
            {creating ? 'Shorts in Arbeit' : batches.some(b => b.clips.length) ? 'Weitere Shorts erstellen' : 'Shorts erstellen'}
        </button>
    );

    return (
        <>
            <ResultCard {...props} shortsAction={action} />
            {open && info && <ShortsDialog info={info} clip={clip} onClose={() => setOpen(false)} onCreate={create} />}
            {(error || shortBatches.error) && <div role="alert" className="text-sm text-red-300 xl:col-span-2">
                {error || shortBatches.error} <button className="ml-2 underline" onClick={() => { setError(''); refresh(); }}>Erneut laden</button>
            </div>}
            {batches.map(batch => (
                <Fragment key={batch.job_id}>
                    <div className="min-w-0 pt-3 xl:col-span-2">
                        <div className="flex flex-wrap items-center gap-2 text-sm">
                            <Scissors size={15} className="text-sky-300" />
                            <h3 className="font-semibold">Shorts · {sources.find(([id]) => id === batch.short_source)?.[1]}</h3>
                            <span className="text-xs tabular-nums text-zinc-400">
                                {batch.clips.length}{batch.requested_count ? ' / ' + batch.requested_count : ''} fertig
                            </span>
                            {busy(batch) ? (
                                <button onClick={() => cancel(batch.job_id)} className="ml-auto p-1 text-xs text-zinc-400 hover:text-white">Abbrechen</button>
                            ) : batch.clips.length > 0 && (
                                <a className="ml-auto flex items-center gap-1 text-xs text-sky-300" href={getApiUrl('/api/jobs/' + batch.job_id + '/download-all')} download>
                                    <Download size={14} /> Shorts als ZIP
                                </a>
                            )}
                        </div>
                        {busy(batch) && (
                            <div role="status" className="mt-2 text-xs text-zinc-400">
                                {batch.phase_label || 'Warteschlange'} · {Math.round(batch.progress_percent || 0)} %
                                <div className="mt-2 h-1 overflow-hidden rounded-full bg-white/10">
                                    <div className="h-full bg-sky-300 transition-all" style={{ width: (batch.progress_percent || 0) + '%' }} />
                                </div>
                            </div>
                        )}
                        {batch.status === 'failed' && <p className="mt-2 text-xs text-amber-300">{batch.error_summary || 'Shorts konnten nicht erstellt werden.'}</p>}
                        {batch.status === 'completed' && batch.clips.length < batch.requested_count &&
                            <p className="mt-2 text-xs text-zinc-400">Für diese Auswahl gab es weniger passende, unterschiedliche Szenen.</p>}
                    </div>
                    {!busy(batch) && batch.clips.map((short, i) => (
                        <ResultCard {...props} key={short.video_url} clip={short} index={i} jobId={batch.job_id}
                            onPlay={batch.short_source === 'long' ? undefined : props.onPlay}
                            onPause={batch.short_source === 'long' ? undefined : props.onPause}
                            onVersionChange={refresh} />
                    ))}
                </Fragment>
            ))}
        </>
    );
}

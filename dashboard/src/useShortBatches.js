import { useEffect, useState } from 'react';
import { getApiUrl } from './config';
import { readApiError } from './apiError';

export const batchBusy = job => ['queued', 'processing', 'stalled'].includes(job.status);
const batchUrl = (jobId, index) => getApiUrl('/api/jobs/' + jobId + '/clips/' + index + '/shorts');

// Live at dashboard level so switching tabs, editing the parent or restoring
// the session cannot orphan an active batch or make New Project forget it.
export function useShortBatches(jobId, clips) {
    const [snapshot, setSnapshot] = useState(null);
    const [revision, setRevision] = useState(0);
    const [posting, setPosting] = useState(false);
    const refresh = () => setRevision(n => n + 1);
    const indices = (clips || []).flatMap((clip, i) => clip.video_type === 'long' ? [i] : []);
    const key = indices.join(',');
    const current = key && snapshot?.id === jobId ? snapshot : null;
    const groups = current?.groups || {};
    const batches = Object.values(groups).flatMap(group => group.batches);
    // An unsuccessful first poll after a reload is not proof that the
    // server has stopped. Keep the project until a definitive response.
    const active = posting || (key !== '' && (!current || current.unknown)) || batches.some(batchBusy);

    useEffect(() => {
        if (!key || !jobId) return;
        const controller = new AbortController();
        let timer;
        const read = async () => {
            try {
                const entries = await Promise.all(key.split(',').map(async i => {
                    const response = await fetch(batchUrl(jobId, i), { signal: controller.signal, cache: 'no-store' });
                    if (!response.ok) {
                        const error = new Error(await readApiError(response));
                        error.status = response.status;
                        throw error;
                    }
                    const data = await response.json();
                    if (!Array.isArray(data?.batches)) throw new Error('Shorts konnten nicht geladen werden.');
                    return [i, data];
                }));
                if (controller.signal.aborted) return;
                setSnapshot({ id: jobId, groups: Object.fromEntries(entries) });
                if (entries.some(([, info]) => info.batches.some(batchBusy))) timer = setTimeout(read, 2000);
            } catch (e) {
                if (controller.signal.aborted) return;
                const unknown = ![404, 410].includes(e.status);
                setSnapshot(prev => ({
                    id: jobId, groups: unknown && prev?.id === jobId ? prev.groups : {}, error: e.message, unknown,
                }));
                if (unknown) timer = setTimeout(read, 6000);
            }
        };
        read();
        return () => { controller.abort(); clearTimeout(timer); };
    }, [jobId, key, clips, revision]);

    async function create(index, options, apiKey) {
        if (!apiKey) throw new Error('Bitte hinterlege deinen Gemini-Key in den Einstellungen.');
        setPosting(true);
        try {
            const response = await fetch(batchUrl(jobId, index), {
                method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Gemini-Key': apiKey },
                body: JSON.stringify(options),
            });
            if (!response.ok) throw new Error(await readApiError(response));
            const batch = await response.json();
            const next = { ...batch, clips: [], short_source: options.source };
            setSnapshot(prev => {
                const group = prev.groups[index];
                const jobs = [next, ...group.batches.filter(b => b.job_id !== batch.job_id)];
                return { ...prev, groups: { ...prev.groups, [index]: { ...group, batches: jobs } } };
            });
        } finally {
            setPosting(false);
            refresh();
        }
    }

    const ready = batches.filter(job => !batchBusy(job)).flatMap(job =>
        job.clips.map((clip, index) => ({ clip, index, jobId: job.job_id })));
    return { groups, ready, active, create, refresh, error: current?.error };
}

import { useCallback, useEffect, useRef, useState } from 'react';
import { getApiUrl } from './config';
import { readApiError } from './apiError';

async function request(path, method, data, signal) {
    const response = await fetch(getApiUrl('/api/projects' + path), {
        signal, method, cache: 'no-store',
        headers: data ? { 'Content-Type': 'application/json' } : {},
        body: data ? JSON.stringify(data) : undefined,
    });
    if (!response.ok) throw new Error(await readApiError(response));
    return response.json();
}

export function useProjects(activeTab, status, results, creatingShorts) {
    const [snapshot, setSnapshot] = useState(null);
    const [error, setError] = useState('');
    const [pending, setPending] = useState(null);
    const controller = useRef(null);
    const writing = useRef(false);

    const refresh = useCallback(async () => {
        controller.current?.abort();
        const current = new AbortController();
        controller.current = current;
        try {
            const data = await request('', 'GET', null, current.signal);
            if (!current.signal.aborted && Array.isArray(data.projects)) {
                setSnapshot({ ...data, offset: data.now - Date.now() / 1000 });
                setError('');
            }
        } catch (e) {
            if (!current.signal.aborted) setError(e.message);
        }
    }, []);

    useEffect(() => {
        // Partial results may arrive every two seconds. Refresh on phase
        // changes, when a completed clip changes, or on entering the library.
        refresh();
        const timer = setInterval(refresh, activeTab === 'projects' ? 30000 : 120000);
        const focus = () => { if (!document.hidden) refresh(); };
        document.addEventListener('visibilitychange', focus);
        return () => {
            clearInterval(timer);
            controller.current?.abort();
            document.removeEventListener('visibilitychange', focus);
        };
    }, [activeTab, status, results, creatingShorts, refresh]);

    async function change(id, action, options) {
        if (writing.current) throw new Error('Das Projekt wird gerade aktualisiert.');
        writing.current = true;
        setPending(id);
        const suffix = action === 'settings' ? '' : '/' + action;
        try {
            const result = await request('/' + encodeURIComponent(id) + suffix,
                action === 'settings' ? 'PATCH' : 'POST', options);
            await refresh();
            return result;
        } catch (e) {
            await refresh();
            throw e;
        } finally {
            writing.current = false;
            setPending(null);
        }
    }

    const now = Date.now() / 1000 + (snapshot?.offset || 0);
    const projects = snapshot?.projects || [];
    const expiring = projects.filter(project => project.expires && project.expires - now <= 7200);
    return { projects, storage: snapshot?.storage, now, expiring, error, pending, refresh, change };
}

import { useEffect, useRef } from 'react';
import '../captions/fonts/fonts.css';
import '../captions/renderer';

export default function StudioCaption({ preset, color, size, showOrbit, showHeart, showStreaks, longformMode, aspect, position, compact = false }) {
    const ref = useRef(null);
    const height = compact ? 218 : 960;
    const width = compact ? 388 : Math.max(1, Math.round(height * aspect));

    useEffect(() => {
        const canvas = ref.current;
        const { ready, draw, sample } = window.OpenShortsCaptions;
        const options = { preset, color, size, showOrbit, showHeart, showStreaks, longformMode, position, compact };
        let cancelled = false;
        let frame;
        ready().then(() => {
            if (cancelled) return;
            draw(canvas, sample, 1.48, options);
            if (compact || window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;

            const start = performance.now();
            let lastTick = -1;
            const update = now => {
                const tick = Math.floor((now - start) * 0.03);
                if (tick !== lastTick) {
                    draw(canvas, sample, (tick + 44) % 72 / 30, options);
                    lastTick = tick;
                }
                frame = requestAnimationFrame(update);
            };
            frame = requestAnimationFrame(update);
        });
        return () => {
            cancelled = true;
            cancelAnimationFrame(frame);
        };
    }, [preset, color, size, showOrbit, showHeart, showStreaks, longformMode, position, compact, width, height]);

    return <canvas ref={ref} width={width} height={height} aria-hidden="true"
        className={compact ? 'h-14 sm:h-[68px] w-full object-contain' : 'absolute inset-0 w-full h-full object-contain pointer-events-none'} />;
}

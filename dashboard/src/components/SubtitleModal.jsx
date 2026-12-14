import React, { useState } from 'react';
import { X, Type, Loader2 } from 'lucide-react';
import StudioCaption from './StudioCaption';

const STUDIO_PRESETS = window.OpenShortsCaptions.presets;

const FONT_OPTIONS = [
    { value: 'Verdana', label: 'Verdana' },
    { value: 'Arial', label: 'Arial' },
    { value: 'Arial Black', label: 'Arial Black' },
    { value: 'Impact', label: 'Impact' },
    { value: 'Helvetica', label: 'Helvetica' },
    { value: 'Georgia', label: 'Georgia' },
    { value: 'Courier New', label: 'Courier New' },
];

const SIGNATURE_PRESETS = [
    {
        id: 'neon-sweep',
        preset: 'neon_sweep',
        label: 'Neon Sweep',
        eyebrow: 'LINE REVEAL',
        description: 'Spoken prefix glows; every caption block changes neon color.',
        style: 'karaoke',
        effect: 'glow',
        highlightColor: '#18F8F4',
        baseOpacity: 1,
        uppercase: true,
        fontName: 'Arial Black',
        fontSize: 20,
        borderWidth: 1,
    },
    {
        id: 'neon-tube',
        preset: 'neon_tube',
        label: 'Neon Tube',
        eyebrow: 'CRISP NEON',
        description: 'Dark contour keeps letters sharp; spoken words light up as neon tubes.',
        style: 'karaoke',
        effect: 'glow',
        highlightColor: '#18F8F4',
        baseOpacity: 1,
        uppercase: true,
        fontName: 'Arial Black',
        fontSize: 20,
        borderWidth: 1,
    },
    {
        id: 'rainbow-word',
        preset: 'rainbow_word',
        label: 'Rainbow Word',
        eyebrow: 'SPECTRUM FLOW',
        description: 'Only the current word appears with a smooth flowing spectrum.',
        style: 'karaoke',
        effect: 'glow',
        highlightColor: '#18F8F4',
        baseOpacity: 1,
        uppercase: true,
        fontName: 'Arial Black',
        fontSize: 29,
        borderWidth: 1,
    },
];

const COLOR_PRESETS = [
    { color: '#FFFFFF', label: 'White' },
    { color: '#FFFF00', label: 'Yellow' },
    { color: '#00FFFF', label: 'Cyan' },
    { color: '#00FF00', label: 'Green' },
    { color: '#FF0000', label: 'Red' },
    { color: '#FF69B4', label: 'Pink' },
];

const HIGHLIGHT_PRESETS = [
    { color: '#FFD700', label: 'Gold' },
    { color: '#22C55E', label: 'Green' },
    { color: '#EC4899', label: 'Pink' },
    { color: '#38BDF8', label: 'Blue' },
    { color: '#F97316', label: 'Orange' },
    { color: '#EF4444', label: 'Red' },
];

// Ready-made caption looks (inspired by remotion-captioneer): dimmed base
// text + strong active word, optional glow/pop/box/safe-bounce effect.
const CAPTION_PRESETS = [
    { id: 'tiktok',  label: 'TikTok',    style: 'karaoke', effect: 'none', highlightColor: '#FE2C55', baseOpacity: 0.75, uppercase: false, fontName: 'Verdana', borderWidth: 2 },
    { id: 'reels',   label: 'Reels',     style: 'karaoke', effect: 'none', highlightColor: '#E1306C', baseOpacity: 0.7,  uppercase: false, fontName: 'Verdana', borderWidth: 2 },
    { id: 'shorts',  label: 'Shorts Pop', style: 'karaoke', effect: 'bounce', highlightColor: '#FF0000', baseOpacity: 0.7,  uppercase: false, fontName: 'Verdana', borderWidth: 2 },
    { id: 'gold',    label: 'Gold Glow', style: 'karaoke', effect: 'glow', highlightColor: '#FFD700', baseOpacity: 0.6,  uppercase: false, fontName: 'Verdana', borderWidth: 2 },
    { id: 'neon',    label: 'Neon',      style: 'karaoke', effect: 'glow', highlightColor: '#00FF88', baseOpacity: 0.55, uppercase: false, fontName: 'Verdana', borderWidth: 2 },
    { id: 'cyber',   label: 'Cyber',     style: 'karaoke', effect: 'glow', highlightColor: '#00FFFF', baseOpacity: 0.5,  uppercase: false, fontName: 'Verdana', borderWidth: 2 },
    { id: 'karaoke', label: 'Karaoke',   style: 'karaoke', effect: 'none', highlightColor: '#FF6B6B', baseOpacity: 0.6,  uppercase: false, fontName: 'Verdana', borderWidth: 2 },
    { id: 'minimal', label: 'Minimal',   style: 'karaoke', effect: 'none', highlightColor: '#FFFFFF', baseOpacity: 0.65, uppercase: false, fontName: 'Verdana', borderWidth: 1 },
    { id: 'beast',   label: 'Beast',     style: 'karaoke', effect: 'bounce', highlightColor: '#FFD700', baseOpacity: 1.0,  uppercase: true,  fontName: 'Impact',  borderWidth: 3 },
    { id: 'boxed',   label: 'Boxed',     style: 'karaoke', effect: 'box',  highlightColor: '#7C3AED', baseOpacity: 0.85, uppercase: false, fontName: 'Verdana', borderWidth: 2 },
    { id: 'classic', label: 'Classic',   style: 'classic', effect: 'none', highlightColor: '#FFD700', baseOpacity: 1.0,  uppercase: false, fontName: 'Verdana', borderWidth: 2 },
];

// Each result card owns its own modal instance, so without this every clip
// (and every new job) started from the defaults again.
const STYLE_STORAGE_KEY = 'openshorts_subtitle_style';
// Version 2 added the "auto" position. Settings saved before it carry
// position "bottom" only because that was the default, so they move to
// "auto" once; a "bottom" picked after that is saved as version 2 and stays.
const STYLE_VERSION = 2;

const loadSavedStyle = () => {
    try {
        const raw = localStorage.getItem(STYLE_STORAGE_KEY);
        const saved = raw ? JSON.parse(raw) : null;
        if (saved && saved.styleVersion !== STYLE_VERSION && saved.position === 'bottom') {
            return { ...saved, position: 'auto' };
        }
        return saved;
    } catch {
        return null;
    }
};

const POSITIONS = [
    { id: 'auto', label: 'Auto' },
    { id: 'top', label: 'Top' },
    { id: 'middle', label: 'Middle' },
    { id: 'bottom', label: 'Bottom' },
];

// Shorts safe zone as shares of a portrait frame. Keep in sync with
// DEFAULT_SAFE_BOTTOM / DEFAULT_SAFE_TOP / DEFAULT_SAFE_SIDE in
// caption_placement.py, which places the burned-in captions.
const SAFE_ZONE = { bottom: 0.25, top: 0.10, side: 0.14 };

const percent = (share) => `${share * 100}%`;

// Where the preview shows the caption on a portrait clip: bottom ends on the
// lower safe line, top starts on the upper one, middle sits on 50 %. Auto
// shows the bottom; the seam only applies to stacked two-person scenes.
const portraitOverlayStyle = (position) => {
    const sides = { left: percent(SAFE_ZONE.side), right: percent(SAFE_ZONE.side) };
    if (position === 'top') return { ...sides, top: percent(SAFE_ZONE.top) };
    if (position === 'middle') return { ...sides, top: 0, bottom: 0 };
    return { ...sides, bottom: percent(SAFE_ZONE.bottom) };
};

const saveStyle = (settings) => {
    try {
        localStorage.setItem(STYLE_STORAGE_KEY, JSON.stringify(settings));
    } catch {
        // Private mode or a full quota — remembering is a convenience, not a
        // requirement, so a failure here must never block generating.
    }
};

// CSS approximation of the ASS effects for previews
const effectShadow = (effect, color) => {
    if (effect === 'glow') return `0 0 6px ${color}, 0 0 14px ${color}`;
    return 'none';
};

// Mirrors the backend: dimming is a fully-opaque scaled color, not CSS opacity,
// so the preview matches exactly what gets burned into the video.
const dimmedWhite = (opacity) => {
    const v = Math.round(255 * (0.5 + 0.5 * opacity));
    return `rgb(${v}, ${v}, ${v})`;
};

const RainbowWord = ({ compact = false }) => (
    <span className={`caption-rainbow-word ${compact ? 'caption-signature-compact' : ''}`} aria-label="Brown">
        BROWN
    </span>
);

const SignaturePreview = ({ preset, compact = false, fontName, fontSize }) => {
    const previewFontSize = compact ? undefined : `${Math.round(fontSize * 0.83)}px`;
    const previewStyle = { fontFamily: fontName, fontSize: previewFontSize };

    if (preset === 'rainbow_word') {
        return (
            <span className="caption-signature-stage" style={previewStyle}>
                <RainbowWord compact={compact} />
            </span>
        );
    }

    const tube = preset === 'neon_tube';
    return (
        <span className={`caption-signature-stage caption-neon-sweep ${compact ? 'caption-signature-compact' : ''}`} style={previewStyle}>
            <span className={tube ? 'caption-tube-white' : 'caption-neon-white'}>UND </span>
            <span className={tube ? 'caption-tube-live' : 'caption-neon-live'}>MEINT</span>
            {!compact && <><br /><span className={tube ? 'caption-tube-white' : 'caption-neon-white'}>DER ANDERE</span></>}
        </span>
    );
};

export default function SubtitleModal({
    isOpen, onClose, onGenerate, isProcessing, videoUrl, isLong = false, bulkCount = 0,
    bulkProgress = null, bulkResult = null, onCancelBulk = null, chooseOnly = false,
}) {
    const saved = React.useMemo(loadSavedStyle, []);
    const [position, setPosition] = useState(saved?.position ?? 'auto');
    const [fontSize, setFontSize] = useState(saved?.fontSize ?? 24);
    const [fontName, setFontName] = useState(saved?.fontName ?? 'Verdana');
    const [fontColor, setFontColor] = useState(saved?.fontColor ?? '#FFFFFF');
    const [borderColor, setBorderColor] = useState(saved?.borderColor ?? '#000000');
    const [borderWidth, setBorderWidth] = useState(saved?.borderWidth ?? 2);
    const [bgColor, setBgColor] = useState(saved?.bgColor ?? '#000000');
    const [bgOpacity, setBgOpacity] = useState(saved?.bgOpacity ?? 0.0);
    const [style, setStyle] = useState(saved?.style ?? 'karaoke'); // classic | karaoke (word highlight)
    const [highlightColor, setHighlightColor] = useState(saved?.highlightColor ?? '#FFD700');
    const [effect, setEffect] = useState(saved?.effect ?? 'none'); // none | glow | pop | box | bounce
    const [preset, setPreset] = useState(saved?.preset ?? 'custom');
    const [baseOpacity, setBaseOpacity] = useState(saved?.baseOpacity ?? 1.0);
    const [uppercase, setUppercase] = useState(saved?.uppercase ?? false);
    const [activePreset, setActivePreset] = useState(saved?.activePreset ?? null);
    const [videoAspect, setVideoAspect] = useState(9 / 16);
    const [showOrbit, setShowOrbit] = useState(saved?.showOrbit ?? true);
    const [showHeart, setShowHeart] = useState(saved?.showHeart ?? true);
    const [showStreaks, setShowStreaks] = useState(saved?.showStreaks ?? true);
    const modeKey = isLong ? 'long' : 'short';
    const [longformMode, setLongformMode] = useState(saved?.studioModes?.[modeKey] ?? isLong);
    const [studioColors, setStudioColors] = useState(saved?.studioColors ?? {});

    if (!isOpen) return null;

    const applyPreset = (p) => {
        setActivePreset(p.id);
        setPreset(p.preset || 'custom');
        setStyle(p.style);
        setEffect(p.effect);
        setHighlightColor(p.highlightColor);
        setBaseOpacity(p.baseOpacity);
        setUppercase(p.uppercase);
        setFontName(p.fontName);
        if (p.fontSize) setFontSize(p.fontSize);
        setBorderWidth(p.borderWidth);
        setFontColor('#FFFFFF');
        setBgOpacity(0);
    };

    const markCustom = () => {
        setPreset('custom');
        setActivePreset(null);
    };

    // Clicking an active signature preset turns it off again. Without this the
    // only way back to the manual controls was picking an unrelated classic
    // preset, which is not a discoverable escape hatch.
    const toggleSignaturePreset = (p) => {
        if (activePreset === p.id) markCustom();
        else applyPreset(p);
    };

    // The signature renderers drive colour, effect, dimming and casing
    // themselves and ignore these inputs entirely. They used to stay fully
    // interactive, and touching any of them silently threw the preset away via
    // markCustom() - users dragged the dim slider and lost Neon Sweep without
    // noticing. Position, size and font DO apply, so those stay enabled.
    const signatureActive = preset !== 'custom';
    const studio = STUDIO_PRESETS[preset];
    const decoration = {
        orbit_chrome: ['Orbit ring', showOrbit, setShowOrbit],
        candy_pop: ['Heart', showHeart, setShowHeart],
        redline: ['Speed lines', showStreaks, setShowStreaks],
    }[preset];
    const setStudioColor = color => {
        setHighlightColor(color);
        setStudioColors(previous => ({ ...previous, [preset]: color }));
    };
    const drivenByPreset = signatureActive
        ? 'pointer-events-none select-none opacity-40'
        : '';

    // Scale border width for preview (preview font is small, so amplify the effect)
    const bw = Math.max(borderWidth, 0);
    const bc = borderColor;
    // Build outline text-shadow (8-direction) — always applied for visibility
    const outlineShadow = bw > 0 ? [
        `-${bw}px -${bw}px 0 ${bc}`, `${bw}px -${bw}px 0 ${bc}`,
        `-${bw}px ${bw}px 0 ${bc}`, `${bw}px ${bw}px 0 ${bc}`,
        `0 -${bw}px 0 ${bc}`, `0 ${bw}px 0 ${bc}`,
        `-${bw}px 0 0 ${bc}`, `${bw}px 0 0 ${bc}`,
    ].join(', ') : 'none';

    // A portrait clip keeps its captions inside the Shorts safe zone, so the
    // preview does too. Other shapes keep the old preview.
    const portrait = videoAspect < 1;

    const previewStyle = {
        fontFamily: fontName,
        color: fontColor,
        // Preview scales with the chosen size (24 ≈ the old fixed 20px look)
        fontSize: `${Math.round(fontSize * 0.83)}px`,
        fontWeight: 'bold',
        // Portrait: the overlay is already only as wide as the safe zone.
        maxWidth: portrait ? '100%' : '85%',
        padding: '6px 12px',
        borderRadius: '4px',
        textAlign: 'center',
        lineHeight: '1.3',
        ...(bgOpacity > 0
            ? {
                backgroundColor: `${bgColor}${Math.round(bgOpacity * 255).toString(16).padStart(2, '0')}`,
                textShadow: 'none',
            }
            : { textShadow: outlineShadow }
        ),
    };

    // The sample caption inside the preview overlay.
    const previewCaption = preset !== 'custom' ? (
        <SignaturePreview preset={preset} fontName={fontName} fontSize={fontSize} />
    ) : (
        <span style={{ ...previewStyle, textTransform: uppercase ? 'uppercase' : 'none' }}>
            {style === 'karaoke' ? (
                <>
                    <span style={{ color: dimmedWhite(baseOpacity) }}>This is </span>
                    <span style={{
                        color: effect === 'glow' || effect === 'box' ? '#FFFFFF' : highlightColor,
                        textShadow: effectShadow(effect, highlightColor),
                        ...(effect === 'pop' ? { display: 'inline-block', transform: 'scale(1.12)' } : {}),
                        ...(effect === 'bounce' ? { display: 'inline-block', animation: 'subtitle-bounce 0.6s ease-out both' } : {}),
                        ...(effect === 'box' ? { backgroundColor: highlightColor, borderRadius: '4px', padding: '0 4px' } : {}),
                    }}>how</span>
                    <span style={{ color: dimmedWhite(baseOpacity) }}> your subtitles<br/>will appear on the video</span>
                </>
            ) : (
                <>This is how your subtitles<br/>will appear on the video</>
            )}
        </span>
    );

    return (
        <div className="fixed inset-0 z-[100] flex items-center justify-center p-4 bg-black/80 backdrop-blur-sm animate-[fadeIn_0.2s_ease-out]">
            <div className="bg-[#121214] border border-white/10 p-6 rounded-2xl w-full max-w-6xl shadow-2xl relative flex flex-col md:flex-row gap-6 max-h-[90vh]">
                <button
                    onClick={onClose}
                    className="absolute top-4 right-4 text-zinc-500 hover:text-white z-10"
                >
                    <X size={20} />
                </button>

                {/* Left: Preview */}
                <div
                    className={`${chooseOnly ? 'mx-auto w-auto h-[23vh] md:h-[65vh] shrink-0' : 'flex-1 w-full'} flex flex-col items-center justify-center bg-black rounded-lg border border-white/5 overflow-hidden relative max-h-[600px]`}
                    style={{ aspectRatio: videoAspect }}
                >
                     <video
                        src={videoUrl}
                        className={`w-full h-full ${chooseOnly ? 'object-cover' : 'object-contain'} ${studio ? '' : 'opacity-50'}`}
                        muted
                        playsInline
                        onLoadedMetadata={(event) => {
                            const { videoWidth, videoHeight } = event.currentTarget;
                            if (!chooseOnly && videoWidth > 0 && videoHeight > 0) setVideoAspect(videoWidth / videoHeight);
                        }}
                     />

                     {/* Subtitle Overlay Preview */}
                     {studio ? (
                        <StudioCaption preset={preset} color={highlightColor} size={fontSize}
                            longformMode={longformMode} showStreaks={showStreaks}
                            showOrbit={showOrbit} showHeart={showHeart} aspect={videoAspect} position={position} />
                     ) : portrait ? (
                        // A box with the video's own shape: with the 600 px cap the
                        // preview can be wider than the letterboxed video, and the
                        // safe-zone shares must be measured on the frame itself.
                        <div className="absolute inset-y-0 left-1/2 -translate-x-1/2 max-w-full pointer-events-none" style={{ aspectRatio: videoAspect }}>
                            <div className="absolute text-center transition-all duration-300 flex flex-col items-center justify-center" style={portraitOverlayStyle(position)}>
                                {previewCaption}
                            </div>
                        </div>
                     ) : (
                        <div className={`absolute w-full px-8 text-center transition-all duration-300 pointer-events-none flex flex-col items-center justify-center
                            ${position === 'top' ? 'top-20' : ''}
                            ${position === 'middle' ? 'top-0 bottom-0' : ''}
                            ${position === 'bottom' || position === 'auto' ? 'bottom-20' : ''}
                        `}>
                            {previewCaption}
                        </div>
                     )}
                </div>

                {/* Right: Controls */}
                <div className="w-full md:w-[28rem] flex flex-col overflow-y-auto custom-scrollbar">
                    <h3 className="text-xl font-bold text-white mb-6 flex items-center gap-2">
                        <Type className="text-primary" /> Auto Subtitles
                    </h3>

                    <div className="flex flex-col gap-5 flex-1">
                        <section className="order-first">
                            <h4 className="mb-2 text-xs font-bold uppercase tracking-wider text-zinc-400">Studio captions</h4>
                            <div className="grid grid-cols-3 gap-2">
                                {Object.entries(STUDIO_PRESETS).map(([id, look]) => (
                                    <button key={id} type="button" aria-pressed={preset === id}
                                        onClick={() => toggleSignaturePreset({
                                            id, preset: id, style: 'karaoke', effect: 'none',
                                            highlightColor: studioColors[id] ?? look.color,
                                            fontName: 'Verdana', fontSize: studio ? fontSize : 24,
                                            baseOpacity: 1, uppercase: false, borderWidth: 2,
                                        })}
                                        className={`rounded-xl border bg-zinc-950 px-1 pt-1.5 pb-2 text-[11px] font-semibold transition-colors ${preset === id ? 'border-primary text-primary' : 'border-white/10 text-zinc-300 hover:border-white/40'}`}>
                                        <StudioCaption compact preset={id} color={studioColors[id] ?? look.color}
                                            longformMode={longformMode} showStreaks={showStreaks}
                                            showOrbit={showOrbit} showHeart={showHeart} />
                                        {look.label}
                                    </button>
                                ))}
                            </div>
                            {studio && (
                                <div className="mt-3 space-y-3 rounded-xl border border-white/10 bg-white/[0.03] p-3">
                                    <div className="flex items-center justify-between text-xs">
                                        <span className="font-semibold text-white">Highlight color</span>
                                        <button onClick={() => setStudioColor(studio.color)}
                                            className="text-zinc-400 hover:text-white">Reset color</button>
                                    </div>
                                    <div className="flex flex-wrap items-center gap-2">
                                        {HIGHLIGHT_PRESETS.map(c => (
                                            <button key={c.color} aria-label={c.label} title={c.label}
                                                aria-pressed={highlightColor.toUpperCase() === c.color}
                                                onClick={() => setStudioColor(c.color)}
                                                className="h-6 w-6 rounded-full border-2 border-white/20 aria-pressed:border-white"
                                                style={{ backgroundColor: c.color }} />
                                        ))}
                                        <label className="ml-auto flex cursor-pointer items-center gap-2 text-[11px] text-zinc-300">
                                            {highlightColor.toUpperCase()}
                                            <input type="color" aria-label="Custom highlight color" value={highlightColor}
                                                onChange={event => setStudioColor(event.target.value)}
                                                className="h-7 w-8 cursor-pointer bg-transparent" />
                                        </label>
                                    </div>
                                    {decoration && (
                                        <label className="flex cursor-pointer items-center justify-between border-t border-white/10 pt-3 text-xs font-medium text-white">
                                            {decoration[0]}
                                            <input type="checkbox" className="h-4 w-4 accent-primary"
                                                checked={decoration[1]} onChange={e => decoration[2](e.target.checked)} />
                                        </label>
                                    )}
                                    <label className="flex cursor-pointer items-center justify-between border-t border-white/10 pt-3 text-xs font-medium text-white">
                                        Longform mode
                                        <input type="checkbox" className="h-4 w-4 accent-primary"
                                            checked={longformMode} onChange={e => setLongformMode(e.target.checked)} />
                                    </label>
                                    <p className="text-[11px] leading-snug text-zinc-400">
                                        {longformMode ? 'Full phrases appear together with calmer motion.' : 'Words appear as they are spoken.'}
                                    </p>
                                </div>
                            )}
                        </section>
                        {/* High-fidelity multi-layer glow renderers */}
                        <div>
                            <div className="mb-2 flex items-end justify-between gap-3">
                                <div>
                                    <span className="block text-[9px] font-black tracking-[0.28em] text-cyan-300">SIGNATURE GLOW</span>
                                    <span className="text-xs text-zinc-500">Measured from the CapCut originals</span>
                                </div>
                                <span className="rounded-full border border-cyan-400/20 bg-cyan-400/10 px-2 py-1 text-[8px] font-black tracking-widest text-cyan-200">MULTI-LAYER</span>
                            </div>
                            <div className="grid grid-cols-2 gap-2.5">
                                {SIGNATURE_PRESETS.map((p) => (
                                    <button
                                        key={p.id}
                                        onClick={() => toggleSignaturePreset(p)}
                                        className={`caption-signature-card group relative overflow-hidden rounded-xl border p-3 text-left transition-all ${activePreset === p.id ? 'is-active border-cyan-300/80' : 'border-white/10 hover:border-cyan-300/40'}`}
                                        title={activePreset === p.id ? 'Click again to go back to manual controls' : p.description}
                                    >
                                        <span className="caption-signature-grid" />
                                        <span className="relative flex h-14 items-center justify-center overflow-hidden rounded-lg bg-black/90">
                                            <SignaturePreview preset={p.preset} compact fontName={p.fontName} fontSize={p.fontSize} />
                                        </span>
                                        <span className="relative mt-2 block text-[8px] font-black tracking-[0.2em] text-cyan-300/80">{p.eyebrow}</span>
                                        <span className="relative mt-0.5 block text-xs font-bold text-white">{p.label}</span>
                                        <span className="relative mt-1 block text-[9px] leading-snug text-zinc-500 group-hover:text-zinc-400">{p.description}</span>
                                    </button>
                                ))}
                            </div>
                            {signatureActive && !studio && (
                                <p className="mt-2 rounded-lg border border-cyan-300/10 bg-cyan-300/[0.04] px-3 py-2 text-[10px] leading-relaxed text-cyan-100/70">
                                    Colors, effect, dimming and casing are driven by this preset — those controls are greyed out below. Position, size and font still apply. Click the preset again for manual control.
                                </p>
                            )}
                        </div>

                        {/* Preset Gallery */}
                        <div>
                            <label className="text-xs font-bold text-zinc-400 uppercase tracking-wider mb-2 block">Classic Presets</label>
                            <div className="grid grid-cols-3 gap-2">
                                {CAPTION_PRESETS.map((p) => (
                                    <button
                                        key={p.id}
                                        onClick={() => applyPreset(p)}
                                        className={`group rounded-xl border transition-all overflow-hidden ${activePreset === p.id ? 'border-primary ring-2 ring-primary/40' : 'border-white/10 hover:border-white/40 hover:scale-[1.03]'}`}
                                        title={p.label}
                                    >
                                        <span className="flex h-14 items-center justify-center bg-gradient-to-br from-zinc-700/70 via-zinc-900 to-black px-1 overflow-hidden">
                                            <span
                                                className="text-[15px] font-extrabold tracking-tight leading-none whitespace-nowrap"
                                                style={{
                                                    fontFamily: p.fontName,
                                                    textTransform: p.uppercase ? 'uppercase' : 'none',
                                                    textShadow: '0 1px 2px rgba(0,0,0,0.9)',
                                                }}
                                            >
                                                <span style={{ color: p.style === 'classic' ? '#FFFFFF' : dimmedWhite(p.baseOpacity) }}>So </span>
                                                <span style={{
                                                    color: p.style === 'classic' || p.effect === 'glow' || p.effect === 'box' ? '#FFFFFF' : p.highlightColor,
                                                    textShadow: effectShadow(p.effect, p.highlightColor) !== 'none'
                                                        ? effectShadow(p.effect, p.highlightColor)
                                                        : '0 1px 2px rgba(0,0,0,0.9)',
                                                    ...(p.effect === 'pop' || p.effect === 'bounce' ? { display: 'inline-block', transform: 'scale(1.15)' } : {}),
                                                    ...(p.effect === 'box' ? { backgroundColor: p.highlightColor, borderRadius: '4px', padding: '0 3px' } : {}),
                                                }}>gut</span>
                                            </span>
                                        </span>
                                        <span className={`block py-1 text-center text-[9px] font-medium transition-colors ${activePreset === p.id ? 'text-primary' : 'text-zinc-500 group-hover:text-zinc-300'}`}>{p.label}</span>
                                    </button>
                                ))}
                            </div>
                        </div>

                        {/* Caption Style */}
                        {!studio && <>
                        <div className={drivenByPreset} aria-disabled={signatureActive}>
                            <label className="text-xs font-bold text-zinc-400 uppercase tracking-wider mb-2 block">Style</label>
                            <div className="grid grid-cols-2 gap-2">
                                <button
                                    onClick={() => { setStyle('karaoke'); markCustom(); }}
                                    className={`p-2 rounded-lg border text-center text-xs font-medium transition-all ${style === 'karaoke' ? 'bg-primary/20 border-primary text-white' : 'bg-white/5 border-white/5 text-zinc-400 hover:bg-white/10'}`}
                                >
                                    ✨ Word Highlight
                                </button>
                                <button
                                    onClick={() => { setStyle('classic'); markCustom(); }}
                                    className={`p-2 rounded-lg border text-center text-xs font-medium transition-all ${style === 'classic' ? 'bg-primary/20 border-primary text-white' : 'bg-white/5 border-white/5 text-zinc-400 hover:bg-white/10'}`}
                                >
                                    Classic
                                </button>
                            </div>
                        </div>

                        {/* Effect (karaoke only) */}
                        {style === 'karaoke' && (
                            <div className={`animate-[fadeIn_0.2s_ease-out] ${drivenByPreset}`} aria-disabled={signatureActive}>
                                <label className="text-xs font-bold text-zinc-400 uppercase tracking-wider mb-2 block">Effect</label>
                                <div className="grid grid-cols-5 gap-2">
                                    {[
                                        { id: 'none', label: 'None' },
                                        { id: 'glow', label: 'Glow' },
                                        { id: 'pop', label: 'Pop' },
                                        { id: 'bounce', label: 'Safe Bounce' },
                                        { id: 'box', label: 'Box' },
                                    ].map((e) => (
                                        <button
                                            key={e.id}
                                            onClick={() => { setEffect(e.id); markCustom(); }}
                                            className={`p-2 rounded-lg border text-center text-xs font-medium transition-all ${effect === e.id ? 'bg-primary/20 border-primary text-white' : 'bg-white/5 border-white/5 text-zinc-400 hover:bg-white/10'}`}
                                        >
                                            {e.label}
                                        </button>
                                    ))}
                                </div>
                                {effect === 'bounce' && (
                                    <p className="mt-2 text-[10px] leading-snug text-zinc-500">Short words stay still and only highlight, preventing micro-flicker.</p>
                                )}
                                <div className="flex items-center justify-between mt-3">
                                    <label className="text-[10px] text-zinc-500">Dim inactive words</label>
                                    <input
                                        type="range"
                                        min="20"
                                        max="100"
                                        value={Math.round(baseOpacity * 100)}
                                        onChange={(e) => { setBaseOpacity(parseInt(e.target.value) / 100); markCustom(); }}
                                        className="w-32 accent-primary"
                                    />
                                    <span className="text-[10px] text-zinc-500 w-8 text-right">{Math.round(baseOpacity * 100)}%</span>
                                </div>
                                <div className="flex items-center justify-between mt-2">
                                    <label className="text-[10px] text-zinc-500">UPPERCASE</label>
                                    <label className="relative inline-flex items-center cursor-pointer">
                                        <input type="checkbox" checked={uppercase} onChange={(e) => { setUppercase(e.target.checked); markCustom(); }} className="sr-only peer" />
                                        <div className="w-8 h-4 bg-zinc-700 peer-focus:outline-none rounded-full peer peer-checked:after:translate-x-full peer-checked:after:border-white after:content-[''] after:absolute after:top-[0px] after:left-[0px] after:bg-white after:border-gray-300 after:border after:rounded-full after:h-4 after:w-4 after:transition-all peer-checked:bg-primary"></div>
                                    </label>
                                </div>
                            </div>
                        )}

                        {/* Highlight Color (karaoke only) */}
                        {style === 'karaoke' && (
                            <div className={`animate-[fadeIn_0.2s_ease-out] ${drivenByPreset}`} aria-disabled={signatureActive}>
                                <label className="text-xs font-bold text-zinc-400 uppercase tracking-wider mb-2 block">Highlight Color</label>
                                <div className="flex flex-wrap gap-2">
                                    {HIGHLIGHT_PRESETS.map((c) => (
                                        <button
                                            key={c.color}
                                            onClick={() => { setHighlightColor(c.color); markCustom(); }}
                                            className={`w-7 h-7 rounded-full border-2 transition-all ${highlightColor === c.color ? 'border-white scale-110' : 'border-white/20 hover:border-white/50'}`}
                                            style={{ backgroundColor: c.color }}
                                            title={c.label}
                                        />
                                    ))}
                                    <label className="w-7 h-7 rounded-full border-2 border-dashed border-white/20 cursor-pointer flex items-center justify-center hover:border-white/50 transition-all overflow-hidden relative" title="Custom color">
                                        <span className="text-[10px] text-zinc-400">+</span>
                                        <input type="color" value={highlightColor} onChange={(e) => { setHighlightColor(e.target.value); markCustom(); }} className="absolute inset-0 opacity-0 cursor-pointer" />
                                    </label>
                                </div>
                            </div>
                        )}

                        </>}
                        {/* Position Selector */}
                        <div className={studio ? 'order-first' : ''}>
                            <label className="text-xs font-bold text-zinc-400 uppercase tracking-wider mb-2 block">Position</label>
                            <div className="grid grid-cols-4 gap-2">
                                {POSITIONS.map((pos) => (
                                    <button
                                        key={pos.id}
                                        onClick={() => setPosition(pos.id)}
                                        className={`p-2 rounded-lg border text-center text-xs font-medium transition-all ${position === pos.id ? 'bg-primary/20 border-primary text-white' : 'bg-white/5 border-white/5 text-zinc-400 hover:bg-white/10'}`}
                                    >
                                        {pos.label}
                                    </button>
                                ))}
                            </div>
                            <p className="mt-2 text-[10px] leading-snug text-zinc-500">
                                Auto puts captions between two stacked speakers, at the top when the speaker's face sits low and no hook is there, and at the bottom everywhere else. On 9:16 clips every position stays clear of the YouTube Shorts title and buttons.
                            </p>
                        </div>

                        {/* Text Size */}
                        <div className={studio ? 'order-first' : ''}>
                            <div className="flex items-center justify-between mb-2">
                                <label className="text-xs font-bold text-zinc-400 uppercase tracking-wider">Text Size</label>
                                <span className="text-[10px] text-zinc-500">{fontSize}</span>
                            </div>
                            <input
                                type="range"
                                min="14"
                                max={studio ? 24 : 40}
                                aria-label="Text size"
                                value={fontSize}
                                onChange={(e) => setFontSize(parseInt(e.target.value))}
                                className="w-full accent-primary"
                            />
                            <div className="flex justify-between text-[10px] text-zinc-500">
                                <span>Small</span>
                                <span>Large</span>
                            </div>
                        </div>

                        {/* Font Family */}
                        {!studio && <>
                        <div>
                            <label className="text-xs font-bold text-zinc-400 uppercase tracking-wider mb-2 block">Font</label>
                            <select
                                value={fontName}
                                onChange={(e) => setFontName(e.target.value)}
                                className="w-full bg-black/40 border border-white/10 rounded-lg p-2 text-sm text-white focus:outline-none focus:border-primary/50"
                            >
                                {FONT_OPTIONS.map((f) => (
                                    <option key={f.value} value={f.value} style={{ fontFamily: f.value }}>{f.label}</option>
                                ))}
                            </select>
                        </div>

                        {/* Text Color */}
                        <div className={drivenByPreset} aria-disabled={signatureActive}>
                            <label className="text-xs font-bold text-zinc-400 uppercase tracking-wider mb-2 block">Text Color</label>
                            <div className="flex flex-wrap gap-2">
                                {COLOR_PRESETS.map((c) => (
                                    <button
                                        key={c.color}
                                        onClick={() => { setFontColor(c.color); markCustom(); }}
                                        className={`w-7 h-7 rounded-full border-2 transition-all ${fontColor === c.color ? 'border-white scale-110' : 'border-white/20 hover:border-white/50'}`}
                                        style={{ backgroundColor: c.color }}
                                        title={c.label}
                                    />
                                ))}
                                <label className="w-7 h-7 rounded-full border-2 border-dashed border-white/20 cursor-pointer flex items-center justify-center hover:border-white/50 transition-all overflow-hidden relative" title="Custom color">
                                    <span className="text-[10px] text-zinc-400">+</span>
                                    <input type="color" value={fontColor} onChange={(e) => { setFontColor(e.target.value); markCustom(); }} className="absolute inset-0 opacity-0 cursor-pointer" />
                                </label>
                            </div>
                        </div>

                        {/* Border / Outline */}
                        <div className={drivenByPreset} aria-disabled={signatureActive}>
                            <label className="text-xs font-bold text-zinc-400 uppercase tracking-wider mb-2 block">Border</label>
                            <div className="flex items-center gap-3">
                                <label className="relative w-8 h-8 rounded-lg border border-white/10 cursor-pointer overflow-hidden shrink-0" title="Border color">
                                    <div className="w-full h-full" style={{ backgroundColor: borderColor }} />
                                    <input type="color" value={borderColor} onChange={(e) => { setBorderColor(e.target.value); markCustom(); }} className="absolute inset-0 opacity-0 cursor-pointer" />
                                </label>
                                <div className="flex-1">
                                    <input
                                        type="range"
                                        min="0"
                                        max="5"
                                        value={borderWidth}
                                        onChange={(e) => { setBorderWidth(parseInt(e.target.value)); markCustom(); }}
                                        className="w-full accent-primary"
                                    />
                                    <div className="flex justify-between text-[10px] text-zinc-500">
                                        <span>None</span>
                                        <span>Thick</span>
                                    </div>
                                </div>
                            </div>
                        </div>

                        {/* Background Box */}
                        <div className={drivenByPreset} aria-disabled={signatureActive}>
                            <div className="flex items-center justify-between mb-2">
                                <label className="text-xs font-bold text-zinc-400 uppercase tracking-wider">Background Box</label>
                                <label className="relative inline-flex items-center cursor-pointer">
                                    <input type="checkbox" checked={bgOpacity > 0} onChange={(e) => { setBgOpacity(e.target.checked ? 0.5 : 0); markCustom(); }} className="sr-only peer" />
                                    <div className="w-8 h-4 bg-zinc-700 peer-focus:outline-none rounded-full peer peer-checked:after:translate-x-full peer-checked:after:border-white after:content-[''] after:absolute after:top-[0px] after:left-[0px] after:bg-white after:border-gray-300 after:border after:rounded-full after:h-4 after:w-4 after:transition-all peer-checked:bg-primary"></div>
                                </label>
                            </div>
                            {bgOpacity > 0 && (
                                <div className="space-y-3 animate-[fadeIn_0.2s_ease-out]">
                                    <div className="flex items-center gap-3">
                                        <label className="relative w-8 h-8 rounded-lg border border-white/10 cursor-pointer overflow-hidden shrink-0" title="Background color">
                                            <div className="w-full h-full" style={{ backgroundColor: bgColor }} />
                                            <input type="color" value={bgColor} onChange={(e) => { setBgColor(e.target.value); markCustom(); }} className="absolute inset-0 opacity-0 cursor-pointer" />
                                        </label>
                                        <div className="flex-1">
                                            <input
                                                type="range"
                                                min="10"
                                                max="100"
                                                value={Math.round(bgOpacity * 100)}
                                                onChange={(e) => { setBgOpacity(parseInt(e.target.value) / 100); markCustom(); }}
                                                className="w-full accent-primary"
                                            />
                                            <div className="flex justify-between text-[10px] text-zinc-500">
                                                <span>Transparent</span>
                                                <span>{Math.round(bgOpacity * 100)}%</span>
                                            </div>
                                        </div>
                                    </div>
                                </div>
                            )}
                        </div>
                        </>}
                    </div>

                    {/* Bulk runs take minutes. The progress used to live on the
                        button behind this modal, hidden by the backdrop, so the
                        user saw nothing but a spinner and could not stop it. */}
                    {isProcessing && bulkProgress?.total > 0 && (
                        <div className="mt-6 rounded-xl border border-white/10 bg-black/40 p-3">
                            <div className="flex items-center justify-between text-[11px] text-zinc-300 mb-2">
                                <span>Clip {bulkProgress.current} of {bulkProgress.total}</span>
                                {bulkProgress.errors > 0 && (
                                    <span className="text-red-400">{bulkProgress.errors} failed</span>
                                )}
                            </div>
                            <div className="h-1.5 w-full overflow-hidden rounded-full bg-white/10">
                                <div
                                    className="h-full rounded-full bg-gradient-to-r from-yellow-500 to-orange-500 transition-all duration-300"
                                    style={{ width: `${Math.round((bulkProgress.current / bulkProgress.total) * 100)}%` }}
                                />
                            </div>
                            {onCancelBulk && (
                                <button
                                    onClick={onCancelBulk}
                                    className="mt-3 w-full rounded-lg border border-white/10 py-1.5 text-[11px] text-zinc-400 transition-colors hover:bg-white/5 hover:text-white"
                                >
                                    Stop after current clip
                                </button>
                            )}
                        </div>
                    )}

                    {!isProcessing && bulkResult && (
                        <div className={`mt-6 rounded-xl border p-3 text-[11px] ${bulkResult.failed.length > 0 ? 'border-red-500/30 bg-red-500/10 text-red-200' : 'border-green-500/30 bg-green-500/10 text-green-200'}`}>
                            <div className="font-semibold">
                                {bulkResult.cancelled ? 'Stopped: ' : ''}
                                {bulkResult.processed - bulkResult.failed.length} of {bulkResult.total} clips subtitled
                                {bulkResult.failed.length > 0 ? `, ${bulkResult.failed.length} failed` : ''}
                            </div>
                            {bulkResult.failed.length > 0 && (
                                <ul className="mt-2 space-y-0.5">
                                    {bulkResult.failed.slice(0, 5).map((entry) => (
                                        <li key={entry.index} className="truncate">
                                            Clip {entry.index + 1}: {entry.message}
                                        </li>
                                    ))}
                                    {bulkResult.failed.length > 5 && (
                                        <li>…and {bulkResult.failed.length - 5} more</li>
                                    )}
                                </ul>
                            )}
                        </div>
                    )}

                    <div className={studio ? 'sticky bottom-0 z-10 bg-[#121214] pt-3 pb-1' : 'mt-6'}>
                    <button
                        onClick={() => {
                            const settings = { position, fontSize, fontName, fontColor, borderColor, borderWidth, bgColor, bgOpacity, style, preset, highlightColor, effect, baseOpacity, uppercase, showOrbit, showHeart, showStreaks, longformMode };
                            const studioModes = { ...saved?.studioModes, [modeKey]: longformMode };
                            saveStyle({ ...settings, studioModes, studioColors, activePreset, styleVersion: STYLE_VERSION });
                            onGenerate(settings);
                        }}
                        disabled={isProcessing}
                        className="w-full py-4 bg-gradient-to-r from-yellow-500 to-orange-500 hover:from-yellow-400 hover:to-orange-400 disabled:opacity-60 disabled:cursor-not-allowed text-black font-bold rounded-xl shadow-lg shadow-orange-500/20 transition-all active:scale-[0.98] flex items-center justify-center gap-2"
                    >
                        {isProcessing ? <Loader2 size={20} className="animate-spin" /> : <Type size={20} />}
                        {isProcessing
                            ? 'Generating...'
                            : chooseOnly ? 'Stil übernehmen' : bulkCount > 0
                                ? `Apply to all ${bulkCount} clips`
                                : 'Generate Subtitles'}
                    </button>

                    <p className={`text-[10px] text-zinc-500 text-center mt-3 ${studio ? 'hidden sm:block' : ''}`}>
                        {studio ? 'Preview uses sample text. The export follows your spoken words.' : 'Uses AI word-level timestamps to sync perfectly.'}
                    </p>
                    </div>
                </div>
            </div>
        </div>
    );
}

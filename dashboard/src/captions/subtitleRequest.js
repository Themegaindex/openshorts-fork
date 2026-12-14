// Single-clip and bulk renders must send the same presentation settings.
export function subtitleRequest(jobId, index, options, filename) {
    return { job_id: jobId, clip_index: index, input_filename: filename, ...subtitleOptions(options) };
}

export function subtitleOptions(options) {
    return {
        position: options.position,
        font_size: options.fontSize,
        font_name: options.fontName,
        font_color: options.fontColor,
        border_color: options.borderColor,
        border_width: options.borderWidth,
        bg_color: options.bgColor,
        bg_opacity: options.bgOpacity,
        style: options.style,
        preset: options.preset,
        highlight_color: options.highlightColor,
        show_orbit: options.showOrbit,
        show_heart: options.showHeart,
        show_streaks: options.showStreaks,
        longform_mode: options.longformMode,
        effect: options.effect,
        base_opacity: options.baseOpacity,
        uppercase: options.uppercase,
    };
}

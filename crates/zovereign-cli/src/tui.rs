//! Modern terminal UI primitives: rounded panels, progress bars, live redraw, and typo hints.
use super::style::Style;
use std::{
    fmt::Write as _,
    io::{self, IsTerminal, Write},
    sync::atomic::{AtomicBool, Ordering},
    time::Duration,
};

const MIN_CARD_WIDTH: usize = 64;
const MAX_CARD_WIDTH: usize = 96;
const DEFAULT_CARD_WIDTH: usize = 84;
const LABEL_COL_WIDTH: usize = 15;

const SPINNER_FRAMES: [&str; 10] = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"];

static INTERRUPTED: AtomicBool = AtomicBool::new(false);

/// Semantic status tone used for icons, badges, and progress bars.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Tone {
    Ok,
    Warn,
    Fail,
    Info,
    Active,
    Muted,
}

impl Tone {
    /// Crisp single-cell Unicode icon for consistent terminal alignment.
    pub(crate) const fn icon(self) -> &'static str {
        match self {
            Self::Ok => "✓",
            Self::Fail => "✗",
            Self::Warn => "▲",
            Self::Info => "•",
            Self::Active => "●",
            Self::Muted => "○",
        }
    }

    pub(crate) fn paint(self, style: Style, text: &str) -> String {
        match self {
            Self::Ok => style.ok(text),
            Self::Fail => style.fail(text),
            Self::Warn => style.warn(text),
            Self::Info | Self::Active => style.info(text),
            Self::Muted => style.dim(text),
        }
    }

    pub(crate) fn paint_bold(self, style: Style, text: &str) -> String {
        match self {
            Self::Ok => style.ok_bold(text),
            Self::Fail => style.fail_bold(text),
            Self::Warn => style.warn_bold(text),
            Self::Info | Self::Active => style.accent(text),
            Self::Muted => style.dim(text),
        }
    }

    pub(crate) fn styled_icon(self, style: Style) -> String {
        self.paint_bold(style, self.icon())
    }

    pub(crate) fn badge(self, style: Style, label: &str) -> String {
        format!(
            "{} {}",
            self.styled_icon(style),
            self.paint_bold(style, label)
        )
    }
}

/// Lifecycle state for one stage in a horizontal pipeline stepper.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum StepState {
    Done,
    Active,
    Pending,
    Failed,
}

/// Returns the current spinner glyph for the given animation tick.
pub(crate) fn spinner_frame(tick: usize) -> &'static str {
    SPINNER_FRAMES[tick % SPINNER_FRAMES.len()]
}

/// Formats an integer with ASCII thousands separators (e.g. `3,728,012`).
pub(crate) fn format_commas(value: u64) -> String {
    let digits = value.to_string();
    let len = digits.len();
    let mut out = String::with_capacity(len + len / 3);
    for (index, ch) in digits.chars().enumerate() {
        if index > 0 && (len - index).is_multiple_of(3) {
            out.push(',');
        }
        out.push(ch);
    }
    out
}

/// Formats elapsed foreground time as `MM:SS` or `Hh MMm`.
pub(crate) fn format_elapsed(elapsed: Duration) -> String {
    let secs = elapsed.as_secs();
    if secs < 3600 {
        format!("{:02}:{:02}", secs / 60, secs % 60)
    } else {
        format!("{}h {:02}m", secs / 3600, (secs % 3600) / 60)
    }
}

/// Computes the preferred card width for the current terminal.
pub(crate) fn card_width() -> usize {
    if !io::stdout().is_terminal() {
        return DEFAULT_CARD_WIDTH;
    }
    detected_terminal_width()
        .unwrap_or(DEFAULT_CARD_WIDTH)
        .clamp(MIN_CARD_WIDTH, MAX_CARD_WIDTH)
}

#[cfg(unix)]
fn detected_terminal_width() -> Option<usize> {
    if let Ok(cols) = std::env::var("COLUMNS") {
        if let Ok(parsed) = cols.trim().parse::<usize>() {
            if parsed > 0 {
                return Some(parsed);
            }
        }
    }
    let mut winsize = libc::winsize {
        ws_row: 0,
        ws_col: 0,
        ws_xpixel: 0,
        ws_ypixel: 0,
    };
    // SAFETY: `ioctl` with `TIOCGWINSZ` writes a `libc::winsize` struct to our valid pointer.
    let rc = unsafe { libc::ioctl(libc::STDOUT_FILENO, libc::TIOCGWINSZ, &mut winsize) };
    if rc == 0 && winsize.ws_col > 0 {
        Some(usize::from(winsize.ws_col))
    } else {
        None
    }
}

#[cfg(not(unix))]
fn detected_terminal_width() -> Option<usize> {
    std::env::var("COLUMNS")
        .ok()
        .and_then(|cols| cols.trim().parse::<usize>().ok())
        .filter(|&cols| cols > 0)
}

/// Counts visible display columns of a string, ignoring ANSI SGR escape sequences.
pub(crate) fn visible_width(text: &str) -> usize {
    let mut width = 0usize;
    let mut chars = text.chars().peekable();
    while let Some(ch) = chars.next() {
        if ch == '\x1b' && chars.peek() == Some(&'[') {
            chars.next();
            for seq_ch in chars.by_ref() {
                if ('@'..='~').contains(&seq_ch) {
                    break;
                }
            }
            continue;
        }
        width += char_width(ch);
    }
    width
}

fn char_width(ch: char) -> usize {
    if ch.is_control() {
        return 0;
    }
    let code = u32::from(ch);
    // Zero-width combining marks and variation selectors.
    if (0x0300..=0x036F).contains(&code) || (0xFE00..=0xFE0F).contains(&code) || code == 0x200D {
        return 0;
    }
    // Wide emoji and CJK ranges.
    if (0x1F300..=0x1FAFF).contains(&code)
        || (0x2E80..=0x9FFF).contains(&code)
        || (0xAC00..=0xD7AF).contains(&code)
        || (0xF900..=0xFAFF).contains(&code)
        || matches!(ch, '✅' | '❌' | '⏳' | '⌛')
    {
        return 2;
    }
    1
}

/// Word-wraps plain text so each line fits within `max_width` visible columns,
/// keeping short inline `` `command` `` spans intact on one line when they fit.
pub(crate) fn wrap_plain(text: &str, max_width: usize) -> Vec<String> {
    let limit = max_width.max(12);
    let mut lines = Vec::new();
    for raw_line in text.split('\n') {
        if raw_line.is_empty() {
            lines.push(String::new());
            continue;
        }
        let mut current = String::new();
        let mut current_len = 0usize;
        for token in tokenize_preserving_code(raw_line) {
            let token_len = visible_width(&token);
            if current.is_empty() {
                if token_len <= limit {
                    current.push_str(&token);
                    current_len = token_len;
                } else {
                    push_overlong_token(&mut lines, &token, limit);
                }
            } else if current_len + 1 + token_len <= limit {
                current.push(' ');
                current.push_str(&token);
                current_len += 1 + token_len;
            } else {
                lines.push(std::mem::take(&mut current));
                current_len = 0;
                if token_len <= limit {
                    current.push_str(&token);
                    current_len = token_len;
                } else {
                    push_overlong_token(&mut lines, &token, limit);
                }
            }
        }
        if !current.is_empty() {
            lines.push(current);
        }
    }
    if lines.is_empty() {
        lines.push(String::new());
    }
    lines
}

fn tokenize_preserving_code(line: &str) -> Vec<String> {
    let mut tokens = Vec::new();
    let mut chars = line.chars().peekable();
    while let Some(&ch) = chars.peek() {
        if ch.is_whitespace() {
            chars.next();
            continue;
        }
        let mut token = String::new();
        let mut in_code = false;
        while let Some(&c) = chars.peek() {
            if c == '`' {
                in_code = !in_code;
                token.push(c);
                chars.next();
            } else if c.is_whitespace() && !in_code {
                break;
            } else {
                token.push(c);
                chars.next();
            }
        }
        if !token.is_empty() {
            tokens.push(token);
        }
    }
    tokens
}

fn push_overlong_token(lines: &mut Vec<String>, token: &str, limit: usize) {
    if token.contains(char::is_whitespace) {
        let mut current = String::new();
        let mut current_len = 0usize;
        for word in token.split_whitespace() {
            let word_len = visible_width(word);
            if current.is_empty() {
                if word_len <= limit {
                    current.push_str(word);
                    current_len = word_len;
                } else {
                    push_hard_wrapped(lines, word, limit);
                }
            } else if current_len + 1 + word_len <= limit {
                current.push(' ');
                current.push_str(word);
                current_len += 1 + word_len;
            } else {
                lines.push(std::mem::take(&mut current));
                current_len = 0;
                if word_len <= limit {
                    current.push_str(word);
                    current_len = word_len;
                } else {
                    push_hard_wrapped(lines, word, limit);
                }
            }
        }
        if !current.is_empty() {
            lines.push(current);
        }
    } else {
        push_hard_wrapped(lines, token, limit);
    }
}

fn push_hard_wrapped(lines: &mut Vec<String>, token: &str, limit: usize) {
    let mut chunk = String::new();
    let mut chunk_len = 0usize;
    for ch in token.chars() {
        let w = char_width(ch);
        if chunk_len + w > limit && !chunk.is_empty() {
            lines.push(std::mem::take(&mut chunk));
            chunk_len = 0;
        }
        chunk.push(ch);
        chunk_len += w;
    }
    if !chunk.is_empty() {
        lines.push(chunk);
    }
}

/// Renders a smooth Unicode progress bar (`filled` out of `total`, in permille `0..=1000`).
pub(crate) fn progress_bar_permille(
    permille: u64,
    width: usize,
    tone: Tone,
    style: Style,
) -> String {
    let clamped = permille.min(1000);
    let width_u64 = u64::try_from(width).unwrap_or(24);
    let filled_u64 = (clamped * width_u64 + 500) / 1000;
    let filled = usize::try_from(filled_u64).unwrap_or(width).min(width);
    let has_tip = clamped > 0 && filled < width;
    let empty = width.saturating_sub(filled + usize::from(has_tip));

    let mut out = String::new();
    if filled > 0 {
        let bar = "━".repeat(filled);
        out.push_str(&tone.paint_bold(style, &bar));
    }
    if has_tip {
        out.push_str(&tone.paint(style, "╺"));
    }
    if empty > 0 {
        let track = "━".repeat(empty);
        out.push_str(&style.bar_track(track));
    }
    out
}

/// Computes permille (`0..=1000`) from a numerator and denominator safely.
pub(crate) fn permille(done: u64, total: u64) -> u64 {
    if total == 0 {
        return 0;
    }
    let ratio = (u128::from(done.min(total)) * 1000 + u128::from(total) / 2) / u128::from(total);
    u64::try_from(ratio.min(1000)).unwrap_or(1000)
}

/// Formats permille (`0..=1000`) as `XX.X%`.
pub(crate) fn format_percent(permille_val: u64) -> String {
    let clamped = permille_val.min(1000);
    format!("{}.{}%", clamped / 10, clamped % 10)
}

/// Parses a Docker percentage string such as `"12.34%"` into permille (`0..=1000`).
pub(crate) fn parse_percent_permille(raw: &str) -> Option<u64> {
    let trimmed = raw.trim().strip_suffix('%')?.trim();
    let (whole_str, frac_str) = match trimmed.split_once('.') {
        Some((w, f)) => (w, f),
        None => (trimmed, ""),
    };
    let whole: u64 = whole_str.parse().ok()?;
    let tenths: u64 = frac_str
        .chars()
        .next()
        .and_then(|c| c.to_digit(10))
        .map_or(0, u64::from);
    Some((whole.saturating_mul(10).saturating_add(tenths)).min(1000))
}

/// Rounded-border terminal card with exact width alignment and word wrapping.
pub(crate) struct Panel {
    title: String,
    badge: Option<String>,
    style: Style,
    width: usize,
    label_width: usize,
    body: Vec<String>,
    footers: Vec<String>,
}

impl Panel {
    /// Creates a new card sized for the current terminal.
    pub(crate) fn new(title: impl Into<String>, badge: Option<String>, style: Style) -> Self {
        Self::with_width(title, badge, style, card_width())
    }

    /// Creates a new card with an explicit total column width (useful for deterministic tests).
    pub(crate) fn with_width(
        title: impl Into<String>,
        badge: Option<String>,
        style: Style,
        width: usize,
    ) -> Self {
        Self {
            title: title.into(),
            badge,
            style,
            width: width.max(MIN_CARD_WIDTH),
            label_width: LABEL_COL_WIDTH,
            body: Vec::new(),
            footers: Vec::new(),
        }
    }

    /// Overrides the fixed label column width for aligned key-value rows.
    pub(crate) fn label_width(mut self, width: usize) -> Self {
        self.label_width = width.clamp(8, 22);
        self
    }

    fn inner_width(&self) -> usize {
        // `│ ` + content + ` │`
        self.width.saturating_sub(4)
    }

    /// Adds a blank spacer line inside the card.
    pub(crate) fn blank(&mut self) -> &mut Self {
        self.body.push(String::new());
        self
    }

    /// Adds a subtle horizontal divider inside the card, optionally with a section heading.
    pub(crate) fn divider(&mut self, heading: Option<&str>) -> &mut Self {
        let inner = self.width.saturating_sub(2);
        let line = match heading {
            Some(label) => {
                let title = format!(" {} ", self.style.dim(label));
                let title_w = visible_width(&title);
                let left = 2usize;
                let right = inner.saturating_sub(left + title_w);
                format!(
                    "{}{}{}{}",
                    self.style.border("├"),
                    self.style.border("─".repeat(left)),
                    title,
                    self.style.border(format!("{}┤", "─".repeat(right)))
                )
            }
            None => self.style.border(format!("├{}┤", "─".repeat(inner))),
        };
        // Sentinel prefix marks full-width border dividers.
        self.body.push(format!("\x00{line}"));
        self
    }

    /// Adds an aligned status row with automatic word wrapping on long detail strings.
    pub(crate) fn row(&mut self, tone: Tone, label: &str, detail: &str) -> &mut Self {
        self.row_styled(tone, label, detail, None, None)
    }

    /// Adds an aligned status row whose detail text is painted with a tone.
    pub(crate) fn row_toned(
        &mut self,
        tone: Tone,
        label: &str,
        detail: &str,
        detail_tone: Tone,
    ) -> &mut Self {
        self.row_styled(tone, label, detail, Some(detail_tone), None)
    }

    /// Adds an aligned status row with optional dim metadata shown on the right.
    pub(crate) fn row_with_meta(
        &mut self,
        tone: Tone,
        label: &str,
        detail: &str,
        meta: &str,
    ) -> &mut Self {
        self.row_styled(tone, label, detail, None, Some(meta))
    }

    fn row_styled(
        &mut self,
        tone: Tone,
        label: &str,
        detail: &str,
        detail_tone: Option<Tone>,
        meta: Option<&str>,
    ) -> &mut Self {
        let prefix_width = 1 + 2 + self.label_width + 2; // `✓` + `  ` + label + `  `
        let detail_width = self.inner_width().saturating_sub(prefix_width).max(16);
        let padded_label = pad_plain(label, self.label_width);
        let styled_label = self.style.bold(&padded_label);
        let icon = tone.styled_icon(self.style);

        let wrapped = wrap_plain(detail, detail_width);
        let indent = " ".repeat(prefix_width);
        for (idx, line) in wrapped.iter().enumerate() {
            let painted_line = match detail_tone {
                Some(t) => t.paint(self.style, line),
                None => line.clone(),
            };
            if idx == 0 {
                let first_line = if let Some(meta_text) = meta {
                    let meta_styled = self.style.dim(meta_text);
                    let meta_w = visible_width(meta_text);
                    let line_w = visible_width(line);
                    if line_w + 2 + meta_w <= detail_width {
                        let gap = detail_width.saturating_sub(line_w + meta_w);
                        format!("{painted_line}{}{meta_styled}", " ".repeat(gap))
                    } else {
                        format!("{painted_line} {meta_styled}")
                    }
                } else {
                    painted_line
                };
                self.body
                    .push(format!("{icon}  {styled_label}  {first_line}"));
            } else {
                self.body.push(format!("{indent}{painted_line}"));
            }
        }
        self
    }

    /// Adds a key-value row without a status icon (clean metadata row).
    pub(crate) fn kv(&mut self, label: &str, value: &str) -> &mut Self {
        let prefix_width = 3 + self.label_width + 2;
        let detail_width = self.inner_width().saturating_sub(prefix_width).max(16);
        let padded_label = pad_plain(label, self.label_width);
        let styled_label = self.style.dim(&padded_label);
        let indent = " ".repeat(prefix_width);

        for (idx, line) in wrap_plain(value, detail_width).into_iter().enumerate() {
            if idx == 0 {
                self.body.push(format!("   {styled_label}  {line}"));
            } else {
                self.body.push(format!("{indent}{line}"));
            }
        }
        self
    }

    /// Adds a visual progress-bar row with percentage/right label and optional dim subline.
    pub(crate) fn bar_row(
        &mut self,
        tone: Tone,
        label: &str,
        permille_val: u64,
        right_label: &str,
        subline: Option<&str>,
    ) -> &mut Self {
        let prefix_width = 1 + 2 + self.label_width + 2;
        let detail_width = self.inner_width().saturating_sub(prefix_width).max(24);
        let right_w = visible_width(right_label);
        let bar_w = detail_width.saturating_sub(right_w + 2).clamp(12, 32);
        let bar = progress_bar_permille(permille_val, bar_w, tone, self.style);
        let padded_label = pad_plain(label, self.label_width);
        let icon = tone.styled_icon(self.style);
        let right_styled = tone.paint_bold(self.style, right_label);

        self.body.push(format!(
            "{icon}  {}  {bar}  {right_styled}",
            self.style.bold(&padded_label)
        ));
        if let Some(sub) = subline {
            let indent = " ".repeat(prefix_width);
            for line in wrap_plain(sub, detail_width) {
                self.body.push(format!("{indent}{}", self.style.dim(&line)));
            }
        }
        self
    }

    /// Adds a compact horizontal lifecycle stepper inside the card.
    pub(crate) fn pipeline(
        &mut self,
        steps: &[(&str, StepState)],
        tick: Option<usize>,
    ) -> &mut Self {
        let mut rendered = Vec::with_capacity(steps.len());
        for (name, state) in steps {
            let token = match state {
                StepState::Done => format!(
                    "{} {}",
                    Tone::Ok.styled_icon(self.style),
                    self.style.ok(*name)
                ),
                StepState::Active => {
                    let glyph = tick.map_or("●", spinner_frame);
                    format!("{} {}", self.style.accent(glyph), self.style.accent(*name))
                }
                StepState::Failed => format!(
                    "{} {}",
                    Tone::Fail.styled_icon(self.style),
                    self.style.fail_bold(*name)
                ),
                StepState::Pending => format!("{} {}", self.style.dim("○"), self.style.dim(*name)),
            };
            rendered.push(token);
        }
        let sep = format!(" {} ", self.style.dim("─"));
        let joined = rendered.join(&sep);
        if visible_width(&joined) <= self.inner_width() {
            self.body.push(joined);
        } else {
            // Fall back to a tighter separator on narrow terminals.
            let tight_sep = format!(" {} ", self.style.dim("·"));
            let tight = rendered.join(&tight_sep);
            if visible_width(&tight) <= self.inner_width() {
                self.body.push(tight);
            } else {
                // Split cleanly across two balanced lines.
                let mid = rendered.len().div_ceil(2);
                self.body.push(rendered[..mid].join(&tight_sep));
                self.body.push(rendered[mid..].join(&tight_sep));
            }
        }
        self
    }

    /// Adds a plain wrapped note line inside the card.
    pub(crate) fn note(&mut self, text: &str, tone: Option<Tone>) -> &mut Self {
        let max_w = self.inner_width().saturating_sub(2).max(20);
        for line in wrap_plain(text, max_w) {
            let styled = match tone {
                Some(t) => t.paint(self.style, &line),
                None => line,
            };
            self.body.push(styled);
        }
        self
    }

    /// Adds a pre-formatted line inside the card without re-wrapping.
    pub(crate) fn line(&mut self, text: impl Into<String>) -> &mut Self {
        self.body.push(text.into());
        self
    }

    /// Adds a footer line rendered cleanly below the card bottom border.
    pub(crate) fn footer(&mut self, line: impl Into<String>) -> &mut Self {
        self.footers.push(line.into());
        self
    }

    /// Renders the complete card and optional footers into a UTF-8 string.
    pub(crate) fn render(&self) -> String {
        let mut out = String::new();
        let inner = self.width.saturating_sub(2);

        // Top border: `╭─ ◆ Zovereign · Title ──────── ✓ Ready ─╮`
        let brand = self.style.brand("◆ Zovereign");
        let left_title = if self.title.is_empty() {
            format!(" {brand} ")
        } else {
            format!(
                " {brand} {} {} ",
                self.style.dim("·"),
                self.style.bold(&self.title)
            )
        };
        let left_w = visible_width(&left_title);
        let right_badge = self.badge.as_ref().map(|b| format!(" {b} "));
        let right_w = right_badge.as_deref().map_or(0, visible_width);
        let lead = 1usize;
        let trail = usize::from(right_badge.is_some());
        let fill = inner.saturating_sub(lead + left_w + right_w + trail);

        let _ = write!(
            out,
            "{}{}{}{}",
            self.style.border("╭"),
            self.style.border("─".repeat(lead)),
            left_title,
            self.style.border("─".repeat(fill)),
        );
        if let Some(badge) = right_badge {
            let _ = write!(
                out,
                "{}{}{}",
                badge,
                self.style.border("─".repeat(trail)),
                self.style.border("╮"),
            );
        } else {
            let _ = write!(out, "{}", self.style.border("╮"));
        }
        out.push('\n');

        let content_width = self.inner_width();
        let vbar = self.style.border("│");
        for line in &self.body {
            if let Some(divider) = line.strip_prefix('\x00') {
                let _ = writeln!(out, "{divider}");
                continue;
            }
            let vis = visible_width(line);
            if vis <= content_width {
                let pad = " ".repeat(content_width - vis);
                let _ = writeln!(out, "{vbar} {line}{pad} {vbar}");
            } else {
                // Keep long unbreakable tokens readable without smashing the left border.
                let _ = writeln!(out, "{vbar} {line}");
            }
        }

        let _ = writeln!(
            out,
            "{}",
            self.style.border(format!("╰{}╯", "─".repeat(inner)))
        );
        for footer in &self.footers {
            let _ = writeln!(out, "{footer}");
        }
        out
    }
}

fn pad_plain(text: &str, width: usize) -> String {
    let vis = visible_width(text);
    if vis >= width {
        text.to_owned()
    } else {
        format!("{text}{}", " ".repeat(width - vis))
    }
}

/// Returns whether a `SIGINT` (`Ctrl+C`) has been observed since the handler was installed.
pub(crate) fn is_interrupted() -> bool {
    INTERRUPTED.load(Ordering::SeqCst)
}

/// RAII guard that catches `SIGINT` cleanly on Unix and restores the prior handler on drop.
pub(crate) struct SigintGuard {
    #[cfg(unix)]
    previous: libc::sigaction,
    #[cfg(unix)]
    installed: bool,
}

#[cfg(unix)]
extern "C" fn handle_sigint(_sig: libc::c_int) {
    INTERRUPTED.store(true, Ordering::SeqCst);
}

impl SigintGuard {
    /// Installs the `SIGINT` flag handler and clears any previous interrupt state.
    pub(crate) fn install() -> Self {
        INTERRUPTED.store(false, Ordering::SeqCst);
        #[cfg(unix)]
        {
            // SAFETY: `sigaction` is a plain C struct zero-initialized before setting `sa_sigaction`.
            let mut previous: libc::sigaction = unsafe { std::mem::zeroed() };
            // SAFETY: `sigaction` is a plain C struct zero-initialized before setting `sa_sigaction`.
            let mut action: libc::sigaction = unsafe { std::mem::zeroed() };
            #[expect(
                clippy::as_conversions,
                reason = "POSIX sigaction expects a function pointer address stored as usize"
            )]
            {
                action.sa_sigaction = handle_sigint as *const () as usize;
            }
            // SAFETY: `sigemptyset` initializes `action.sa_mask` to an empty signal set.
            unsafe { libc::sigemptyset(&mut action.sa_mask) };
            action.sa_flags = 0;
            // SAFETY: `handle_sigint` is async-signal-safe (single atomic store) and `previous` is valid.
            let rc = unsafe { libc::sigaction(libc::SIGINT, &action, &mut previous) };
            Self {
                previous,
                installed: rc == 0,
            }
        }
        #[cfg(not(unix))]
        {
            Self {}
        }
    }
}

impl Drop for SigintGuard {
    fn drop(&mut self) {
        #[cfg(unix)]
        if self.installed {
            // SAFETY: `self.previous` was populated by `libc::sigaction` during `install()`.
            unsafe {
                libc::sigaction(libc::SIGINT, &self.previous, std::ptr::null_mut());
            }
        }
    }
}

/// Output mode for [`LiveScreen`]: in-place cursor redraw vs append-only stream.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum ScreenMode {
    Interactive,
    Stream,
}

/// Flicker-free in-place terminal renderer for live commands (`up`, `status --watch`, `stats --watch`).
pub(crate) struct LiveScreen {
    mode: ScreenMode,
    rendered_lines: usize,
    last_plain_frame: String,
    cursor_hidden: bool,
}

impl LiveScreen {
    /// Starts a live screen session; hides cursor on interactive terminals.
    pub(crate) fn new(mode: ScreenMode) -> Self {
        let mut screen = Self {
            mode,
            rendered_lines: 0,
            last_plain_frame: String::new(),
            cursor_hidden: false,
        };
        if mode == ScreenMode::Interactive {
            let mut out = io::stdout().lock();
            if out.write_all(b"\x1b[?25l").is_ok() && out.flush().is_ok() {
                screen.cursor_hidden = true;
            }
        }
        screen
    }

    /// Renders a new frame, updating in place on interactive terminals or printing diffs when piped.
    pub(crate) fn draw(&mut self, frame: &str) -> io::Result<()> {
        let mut out = io::stdout().lock();
        if self.mode == ScreenMode::Interactive {
            if self.rendered_lines > 0 {
                write!(out, "\x1b[{}A\r\x1b[J", self.rendered_lines)?;
            }
            out.write_all(frame.as_bytes())?;
            out.flush()?;
            self.rendered_lines = frame.lines().count();
        } else if frame != self.last_plain_frame {
            out.write_all(frame.as_bytes())?;
            out.flush()?;
            self.last_plain_frame = frame.to_owned();
        }
        Ok(())
    }

    /// Restores the cursor and prints an optional closing line below the last frame.
    pub(crate) fn finish(mut self, closing_note: Option<&str>) -> io::Result<()> {
        self.restore_cursor();
        if let Some(note) = closing_note {
            let mut out = io::stdout().lock();
            writeln!(out, "\n{note}")?;
            out.flush()?;
        }
        Ok(())
    }

    fn restore_cursor(&mut self) {
        if self.cursor_hidden {
            let mut out = io::stdout().lock();
            let _ = out.write_all(b"\x1b[?25h");
            let _ = out.flush();
            self.cursor_hidden = false;
        }
    }
}

impl Drop for LiveScreen {
    fn drop(&mut self) {
        self.restore_cursor();
    }
}

#[cfg(test)]
mod tests {
    use super::{
        format_commas, format_elapsed, format_percent, parse_percent_permille, permille,
        progress_bar_permille, visible_width, wrap_plain, Panel, StepState, Style, Tone,
    };
    use std::time::Duration;

    #[test]
    fn visible_width_strips_ansi_sequences() {
        let plain = "✓ Ready";
        let colored = Style::Ansi.ok_bold(plain);
        assert_eq!(visible_width(plain), 7);
        assert_eq!(visible_width(&colored), 7);
    }

    #[test]
    fn panel_rows_keep_exact_right_border_alignment() {
        let mut panel = Panel::with_width(
            "Preflight Check",
            Some(Tone::Ok.badge(Style::Plain, "Ready")),
            Style::Plain,
            72,
        );
        panel.blank();
        panel.row(Tone::Ok, "Docker", "linux (x86_64)");
        panel.row_with_meta(Tone::Ok, "CPUs", "12 available", "(min 4)");
        panel.bar_row(
            Tone::Ok,
            "Storage",
            942,
            "868.05 / 921.09 GiB free",
            Some("Minimum 700 GiB free required"),
        );
        panel.row(
            Tone::Info,
            "CPU flags",
            "BMI2 and ADX verified inside Docker during setup",
        );
        panel.blank();
        let rendered = panel.render();
        for line in rendered.lines() {
            assert_eq!(visible_width(line), 72, "misaligned line: {line}");
        }
    }

    #[test]
    fn panel_wraps_long_rows_without_breaking_borders() {
        let mut panel = Panel::with_width("Doctor", None, Style::Ansi, 68);
        panel.row(
            Tone::Fail,
            "Memory",
            "Docker reported an out-of-memory exit. Increase the container memory limit or the memory available to the Docker host/VM, then run `zovereign check`.",
        );
        let rendered = panel.render();
        assert!(rendered.lines().count() >= 5);
        for line in rendered.lines() {
            assert_eq!(visible_width(line), 68, "misaligned wrapped line: {line}");
        }
    }

    #[test]
    fn pipeline_and_progress_bars_render_cleanly() {
        let bar = progress_bar_permille(500, 20, Tone::Active, Style::Plain);
        assert_eq!(visible_width(&bar), 20);
        assert!(bar.contains('━'));
        assert!(bar.contains('╺'));

        let full = progress_bar_permille(1000, 20, Tone::Ok, Style::Plain);
        assert_eq!(full, "━".repeat(20));

        assert_eq!(permille(1, 2), 500);
        assert_eq!(format_percent(524), "52.4%");
        assert_eq!(parse_percent_permille("12.34%"), Some(123));
        assert_eq!(parse_percent_permille("100%"), Some(1000));
        assert_eq!(format_commas(3_728_012), "3,728,012");
        assert_eq!(format_elapsed(Duration::from_secs(75)), "01:15");
        assert_eq!(format_elapsed(Duration::from_secs(3660)), "1h 01m");

        let mut panel = Panel::with_width("Mainnet", None, Style::Plain, 76);
        panel.pipeline(
            &[
                ("Preflight", StepState::Done),
                ("Start", StepState::Done),
                ("Snapshot", StepState::Active),
                ("Restore", StepState::Pending),
                ("Sync", StepState::Pending),
            ],
            Some(0),
        );
        let out = panel.render();
        assert!(out.contains("✓ Preflight"));
        assert!(out.contains("⠋ Snapshot"));
        assert!(out.contains("○ Restore"));
        for line in out.lines() {
            assert_eq!(visible_width(line), 76, "misaligned pipeline line: {line}");
        }
    }

    #[test]
    fn wrap_plain_handles_long_unbreakable_tokens() {
        let wrapped = wrap_plain("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", 12);
        assert_eq!(wrapped.len(), 3);
        assert!(wrapped.iter().all(|l| visible_width(l) <= 12));
    }
}

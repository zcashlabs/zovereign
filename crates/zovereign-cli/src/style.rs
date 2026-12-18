//! ANSI terminal color highlighting with standard environment and TTY detection.
use clap::ValueEnum;
use std::{
    env,
    fmt::Display,
    io::{self, IsTerminal},
};

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum Detail {
    Summary,
    Verbose,
}

/// When to emit ANSI color escape sequences in human-readable terminal output.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, ValueEnum)]
pub(crate) enum ColorChoice {
    /// Emit colors when writing to an interactive terminal (respecting `NO_COLOR` and `CLICOLOR*`).
    #[default]
    Auto,
    /// Always emit ANSI color escape sequences (ignored when `--json` is set).
    Always,
    /// Never emit ANSI color escape sequences.
    Never,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum TerminalKind {
    Interactive,
    NonInteractive,
}

/// Terminal text styler that wraps text in ANSI SGR sequences only when enabled.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Style {
    Plain,
    Ansi,
}

impl Style {
    /// Resolve styling for standard output from CLI flags, environment, and TTY status.
    pub(crate) fn for_stdout(choice: ColorChoice) -> Self {
        let terminal = if io::stdout().is_terminal() {
            TerminalKind::Interactive
        } else {
            TerminalKind::NonInteractive
        };
        resolve_style(choice, terminal)
    }

    /// Resolve styling for standard error from CLI flags, environment, and TTY status.
    pub(crate) fn for_stderr(choice: ColorChoice) -> Self {
        let terminal = if io::stderr().is_terminal() {
            TerminalKind::Interactive
        } else {
            TerminalKind::NonInteractive
        };
        resolve_style(choice, terminal)
    }

    fn paint(self, code: &str, text: impl Display) -> String {
        match self {
            Self::Ansi => format!("\x1b[{code}m{text}\x1b[0m"),
            Self::Plain => text.to_string(),
        }
    }

    pub(crate) fn bold(self, text: impl Display) -> String {
        self.paint("1", text)
    }

    pub(crate) fn dim(self, text: impl Display) -> String {
        self.paint("2", text)
    }

    pub(crate) fn ok(self, text: impl Display) -> String {
        self.paint("32", text)
    }

    pub(crate) fn ok_bold(self, text: impl Display) -> String {
        self.paint("1;32", text)
    }

    pub(crate) fn fail(self, text: impl Display) -> String {
        self.paint("31", text)
    }

    pub(crate) fn fail_bold(self, text: impl Display) -> String {
        self.paint("1;31", text)
    }

    pub(crate) fn warn(self, text: impl Display) -> String {
        self.paint("33", text)
    }

    pub(crate) fn warn_bold(self, text: impl Display) -> String {
        self.paint("1;33", text)
    }

    pub(crate) fn info(self, text: impl Display) -> String {
        self.paint("36", text)
    }

    pub(crate) fn accent(self, text: impl Display) -> String {
        self.paint("1;36", text)
    }

    pub(crate) fn border(self, text: impl Display) -> String {
        self.paint("2", text)
    }

    pub(crate) fn brand(self, text: impl Display) -> String {
        self.paint("1;36", text)
    }

    pub(crate) fn bar_track(self, text: impl Display) -> String {
        self.paint("2", text)
    }
}

fn resolve_style(choice: ColorChoice, terminal: TerminalKind) -> Style {
    resolve_style_with_env(
        choice,
        terminal,
        env::var("NO_COLOR").ok().as_deref(),
        env::var("CLICOLOR_FORCE").ok().as_deref(),
        env::var("CLICOLOR").ok().as_deref(),
        env::var("TERM").ok().as_deref(),
    )
}

fn resolve_style_with_env(
    choice: ColorChoice,
    terminal: TerminalKind,
    no_color: Option<&str>,
    clicolor_force: Option<&str>,
    clicolor: Option<&str>,
    term: Option<&str>,
) -> Style {
    match choice {
        ColorChoice::Always => Style::Ansi,
        ColorChoice::Never => Style::Plain,
        ColorChoice::Auto => {
            // Standard no-color.org convention: any non-empty NO_COLOR disables color.
            if no_color.is_some_and(|value| !value.is_empty()) {
                return Style::Plain;
            }
            if clicolor_force.is_some_and(|value| !value.is_empty() && value != "0") {
                return Style::Ansi;
            }
            if clicolor == Some("0") {
                return Style::Plain;
            }
            if term.is_some_and(|value| value.eq_ignore_ascii_case("dumb")) {
                return Style::Plain;
            }
            match terminal {
                TerminalKind::Interactive => Style::Ansi,
                TerminalKind::NonInteractive => Style::Plain,
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::{resolve_style_with_env, ColorChoice, Style, TerminalKind};

    #[test]
    fn explicit_choices_override_terminal_and_env() {
        assert_eq!(
            resolve_style_with_env(
                ColorChoice::Always,
                TerminalKind::NonInteractive,
                Some("1"),
                None,
                Some("0"),
                Some("dumb"),
            ),
            Style::Ansi
        );
        assert_eq!(
            resolve_style_with_env(
                ColorChoice::Never,
                TerminalKind::Interactive,
                None,
                Some("1"),
                None,
                Some("xterm-256color"),
            ),
            Style::Plain
        );
    }

    #[test]
    fn auto_respects_tty_and_standard_env_vars() {
        assert_eq!(
            resolve_style_with_env(
                ColorChoice::Auto,
                TerminalKind::Interactive,
                None,
                None,
                None,
                Some("xterm-256color"),
            ),
            Style::Ansi
        );
        assert_eq!(
            resolve_style_with_env(
                ColorChoice::Auto,
                TerminalKind::NonInteractive,
                None,
                None,
                None,
                Some("xterm-256color"),
            ),
            Style::Plain
        );
        // Non-empty NO_COLOR disables color even when CLICOLOR_FORCE is set.
        assert_eq!(
            resolve_style_with_env(
                ColorChoice::Auto,
                TerminalKind::Interactive,
                Some("1"),
                Some("1"),
                None,
                Some("xterm-256color"),
            ),
            Style::Plain
        );
        // Empty NO_COLOR is ignored per no-color.org.
        assert_eq!(
            resolve_style_with_env(
                ColorChoice::Auto,
                TerminalKind::Interactive,
                Some(""),
                None,
                None,
                Some("xterm-256color"),
            ),
            Style::Ansi
        );
        // CLICOLOR_FORCE enables color on non-TTY streams.
        assert_eq!(
            resolve_style_with_env(
                ColorChoice::Auto,
                TerminalKind::NonInteractive,
                None,
                Some("1"),
                None,
                None,
            ),
            Style::Ansi
        );
        assert_eq!(
            resolve_style_with_env(
                ColorChoice::Auto,
                TerminalKind::NonInteractive,
                None,
                Some("0"),
                None,
                None,
            ),
            Style::Plain
        );
        assert_eq!(
            resolve_style_with_env(
                ColorChoice::Auto,
                TerminalKind::Interactive,
                None,
                None,
                Some("0"),
                Some("xterm-256color"),
            ),
            Style::Plain
        );
        assert_eq!(
            resolve_style_with_env(
                ColorChoice::Auto,
                TerminalKind::Interactive,
                None,
                None,
                None,
                Some("dumb"),
            ),
            Style::Plain
        );
    }

    #[test]
    fn style_wraps_only_when_enabled() {
        assert_eq!(Style::Plain.ok_bold("[ok]"), "[ok]");
        assert_eq!(Style::Plain.fail_bold("[fail]"), "[fail]");

        assert_eq!(Style::Ansi.ok_bold("[ok]"), "\x1b[1;32m[ok]\x1b[0m");
        assert_eq!(Style::Ansi.fail_bold("[fail]"), "\x1b[1;31m[fail]\x1b[0m");
        assert_eq!(Style::Ansi.warn_bold("[warn]"), "\x1b[1;33m[warn]\x1b[0m");
        assert_eq!(Style::Ansi.info("[info]"), "\x1b[36m[info]\x1b[0m");
        assert_eq!(
            Style::Ansi.accent("'zovereign up'"),
            "\x1b[1;36m'zovereign up'\x1b[0m"
        );
    }
}

"""GTK4 GUI for fish-tweak-tool.

Plugins and Prompt tabs (M1) are live; Themes and Settings remain placeholders
that later milestones fill in. Building the shell up-front means each milestone
drops into a fixed slot with no structural churn.
"""

import os
import re
import shutil
import subprocess
import sys
import threading

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib, Gtk  # noqa: E402

import ftt_config  # noqa: E402
import ftt_fisher  # noqa: E402
import ftt_i18n  # noqa: E402
import ftt_managed  # noqa: E402
import ftt_presets  # noqa: E402
import ftt_prompt  # noqa: E402
import ftt_theme  # noqa: E402
import ftt_tinty  # noqa: E402
import log  # noqa: E402
from ftt_i18n import _, N_, ngettext  # noqa: E402

# Light/dark variant for colour-theme-aware themes (Themes tab).
_VARIANTS = ["dark", "light"]

# The consensus must-have fisher plugins: repo → one-line description.
_PLUGINS = [
    ("PatrickF1/fzf.fish", _("Fuzzy search over history, files, git, processes")),
    ("jorgebucaran/autopair.fish", _("Auto-closes brackets, quotes and parentheses")),
    ("meaningful-ooo/sponge", _("Drops failed commands from history")),
    ("nickeb96/puffer-fish", _("Expands .. and ... as you type")),
]

# Installable prompt frameworks: (display/match key, fisher install spec, description).
# Tide installs from a version tag but fisher lists it as the bare repo, so the
# install spec and the match key differ.
_PROMPT_FRAMEWORKS = [
    ("IlanCosman/tide", "IlanCosman/tide@v6", _("Modern async prompt with a setup wizard (tide configure)")),
    ("jorgebucaran/hydro", "jorgebucaran/hydro", _("Ultra-minimal async prompt; fast git + duration")),
    ("pure-fish/pure", "pure-fish/pure", _("Minimal clean prompt; directory + git branch")),
]

# Per-framework detail + first steps, shown in the info panel when a row is selected.
_FRAMEWORK_INFO = {
    "IlanCosman/tide": (
        _("<b>Tide</b> — the most configurable modern fish prompt. Async, so it "
        "renders instantly and fills in git status in the background.\n\n"
        "<b>First steps:</b> after installing, run <tt>tide configure</tt> in a "
        "terminal to launch the interactive wizard (style, icons, colours). "
        "Re-run it any time to change the look.")
    ),
    "jorgebucaran/hydro": (
        _("<b>Hydro</b> — an ultra-minimal async prompt; the fastest of the bunch. "
        "Shows the directory, git branch/status and command duration.\n\n"
        "<b>First steps:</b> zero config needed. Tune the common colours and prompt "
        "symbol below, or set any <tt>hydro_*</tt> variable yourself.")
    ),
    "pure-fish/pure": (
        _("<b>Pure</b> — a clean, minimal prompt ported from zsh Pure. Shows the "
        "directory and git branch; the <tt>❯</tt> symbol turns red when the last "
        "command failed.\n\n"
        "<b>First steps:</b> works out of the box. Tune the common colours and prompt "
        "symbol below, or set any <tt>pure_*</tt> variable yourself.")
    ),
}

_FRAMEWORK_INFO_DEFAULT = _("Select a prompt framework above to see details and first steps.")

# Common tunables surfaced per framework in the Prompt tab. Hydro and Pure have no
# configure wizard (unlike Tide), so we expose their most-used variables directly.
# Each entry is (variable suffix, label, placeholder-default, is_colour): colour
# values are fed to fish's set_color, symbols are literal. The written variable is
# "<framework>_<suffix>", set in the managed block. Placeholders are the plugins'
# real defaults (from their sources).
_HYDRO_CONTROLS = [
    ("symbol_prompt", _("Prompt symbol"), "❱", False),
    ("color_pwd", _("Directory colour"), "blue", True),
    ("color_git", _("Git colour"), "brblack", True),
    ("color_duration", _("Duration colour"), "yellow", True),
    ("color_error", _("Error colour"), "red", True),
    ("color_prompt", _("Prompt-symbol colour"), "magenta", True),
]
_PURE_CONTROLS = [
    ("symbol_prompt", _("Prompt symbol"), "❯", False),
    ("color_primary", _("Primary colour"), "blue", True),
    ("color_info", _("Info colour"), "cyan", True),
    ("color_success", _("Success colour"), "magenta", True),
    ("color_danger", _("Error colour"), "red", True),
    ("color_mute", _("Muted colour (git)"), "brblack", True),
    ("color_warning", _("Duration colour"), "yellow", True),
]
# framework key → (prefs key / variable prefix, display name, control spec)
_FRAMEWORK_CONTROLS = {
    "jorgebucaran/hydro": ("hydro", "Hydro", _HYDRO_CONTROLS),
    "pure-fish/pure": ("pure", "Pure", _PURE_CONTROLS),
}

# Quick-pick glyphs for the prompt-symbol field. All standard Unicode (no Private-Use
# Area), so they render in any font and survive being written to source. The field
# stays a free-text entry — the picker just inserts one, it doesn't restrict input.
_SYMBOL_PRESETS = ["❯", "❱", "➜", "→", "»", "▶", "▸", "λ", "$", "%", "#"]

# Starship is a standalone pacman binary (not a fisher plugin), enabled via
# `starship init fish`. Info panel shown when the Starship radio is selected.
_STARSHIP_INFO = (
    _("<b>Starship</b> — a fast, highly-customisable cross-shell prompt (a single "
    "Rust binary, not a fisher plugin). Applying installs the <tt>starship</tt> "
    "package if needed and enables it via <tt>starship init fish</tt>.\n\n"
    "<b>First steps:</b> configure it in <tt>~/.config/starship.toml</tt>; browse "
    "presets and modules:")
    + " <a href='https://github.com/starship/starship'>github.com/starship/starship</a>."
)

# Starship config + the Kiro default shipped by the kiro-starship package (/etc/skel).
_STARSHIP_CONFIG = os.path.expanduser("~/.config/starship.toml")
_KIRO_STARSHIP_TOML = "/usr/share/kiro/starship/starship.toml"
_KIRO_PRESET = "Kiro default"


def _starship_presets():
    """Preset names: 'Kiro default' (if kiro-starship is installed) + starship's own presets."""
    names = [_KIRO_PRESET] if os.path.isfile(_KIRO_STARSHIP_TOML) else []
    if shutil.which("starship"):
        rc, out, _ = ftt_fisher.run_fish("starship preset --list")
        if rc == 0:
            names += [line.strip() for line in out.splitlines() if line.strip()]
    return names


def _starship_preview(name):
    """Render a starship preset's prompt to ANSI text for a card preview, or '' on failure."""
    if name == _KIRO_PRESET:
        cmd = f"env STARSHIP_CONFIG='{_KIRO_STARSHIP_TOML}' starship prompt"
    else:
        tmp = f"/tmp/ftt-starship-{name}.toml"
        # --force: starship preset refuses to overwrite an existing file, and this
        # fixed path persists across launches — without it every run after the
        # first fails and the preview goes blank.
        cmd = f"starship preset {name} -o '{tmp}' --force; and env STARSHIP_CONFIG='{tmp}' starship prompt"
    rc, out, _ = ftt_fisher.run_fish(cmd)
    return out if rc == 0 else ""


def _starship_card_markup(raw):
    """Markup for a starship preset preview — the first rendered prompt line."""
    cleaned = _NON_SGR_RE.sub("", raw)
    line = next((ln for ln in cleaned.splitlines() if ln.strip()), "")
    return f"<tt><span background='#1d1f21'> {_ansi_to_markup(line)} </span></tt>"


# ── Generic helpers ──────────────────────────────────────────────────────────


def _notice(title, detail):
    """Return a centered informational page (e.g. a missing dependency)."""
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    box.set_valign(Gtk.Align.CENTER)
    box.set_halign(Gtk.Align.CENTER)

    heading = Gtk.Label(label=title)
    heading.add_css_class("placeholder-title")

    sub = Gtk.Label(label=detail)
    sub.add_css_class("placeholder-detail")
    sub.set_selectable(True)

    box.append(heading)
    box.append(sub)
    return box


def _section(title):
    """Return a left-aligned section heading label."""
    lbl = Gtk.Label(label=title, xalign=0)
    lbl.add_css_class("section-title")
    return lbl


def _intro(text):
    """Return a left-aligned wrapped intro/description label."""
    lbl = Gtk.Label(label=text, xalign=0)
    lbl.add_css_class("plugin-desc")
    lbl.set_wrap(True)
    return lbl


def _open_link(label, uri):
    """activate-link handler — open uri in the default browser."""
    _open_url(label.get_root(), uri)
    return True


class _PluginRow:
    """One install target: name, description, repo link, busy spinner, install/remove switch."""

    def __init__(self, plugin, description, on_toggle):
        self.plugin = plugin
        self.busy = False
        self._on_toggle = on_toggle

        self.widget = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self.widget.set_margin_top(8)
        self.widget.set_margin_bottom(8)
        self.widget.set_margin_start(6)
        self.widget.set_margin_end(6)

        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        text.set_hexpand(True)
        name = Gtk.Label(label=plugin, xalign=0)
        name.add_css_class("plugin-name")
        desc = Gtk.Label(label=description, xalign=0)
        desc.add_css_class("plugin-desc")
        desc.set_wrap(True)
        text.append(name)
        text.append(desc)

        link = Gtk.Label()
        link.set_markup(f"<a href='https://github.com/{plugin}'><i>link</i></a>")
        link.set_tooltip_text(_("Open this plugin on GitHub"))
        link.set_valign(Gtk.Align.CENTER)
        link.connect("activate-link", _open_link)

        self.spinner = Gtk.Spinner()
        self.spinner.set_valign(Gtk.Align.CENTER)
        self.spinner.set_visible(False)

        self.switch = Gtk.Switch()
        self.switch.set_valign(Gtk.Align.CENTER)
        self.switch.connect("notify::active", self._switched)

        self.widget.append(text)
        self.widget.append(link)
        self.widget.append(self.spinner)
        self.widget.append(self.switch)

    def _switched(self, _switch, _param):
        # Programmatic state syncs set self.busy so they don't trigger a toggle.
        if self.busy:
            return
        self._on_toggle(self, self.switch.get_active())

    def set_installed(self, installed):
        """Reflect install state on the switch without firing the toggle handler."""
        self.busy = True
        self.switch.set_active(installed)
        self.busy = False

    def set_loading(self, loading):
        """Show the spinner and lock the switch while an operation runs."""
        self.switch.set_sensitive(not loading)
        self.spinner.set_visible(loading)
        if loading:
            self.spinner.start()
        else:
            self.spinner.stop()


# ── Shared fisher-tab behaviour ──────────────────────────────────────────────


class _StatusMixin:
    """A status label in ATT-orange that auto-clears 10s after the last message."""

    def _init_status(self):
        self._status = Gtk.Label(label="", xalign=0)
        self._status.add_css_class("status-line")
        self._status.set_wrap(True)
        self._status_timeout = 0
        return self._status

    def _set_status(self, text, error=False):
        self._status.set_text(text)
        if error:
            self._status.add_css_class("status-error")
        else:
            self._status.remove_css_class("status-error")
        if self._status_timeout:
            GLib.source_remove(self._status_timeout)
            self._status_timeout = 0
        if text:
            self._status_timeout = GLib.timeout_add_seconds(10, self._clear_status)
        return False

    def _clear_status(self):
        self._status.set_text("")
        self._status.remove_css_class("status-error")
        self._status_timeout = 0
        return False


class _FisherTab(_StatusMixin):
    """Common state/toggle logic for a tab whose rows install/remove via fisher."""

    def __init__(self):
        self._rows = {}
        self._status = None
        self._status_timeout = 0

    def _refresh_states(self):
        def worker():
            installed = ftt_fisher.list_installed()
            GLib.idle_add(self._apply_states, installed)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_states(self, installed):
        installed_lower = {p.lower() for p in installed}
        for key, row in self._rows.items():
            row.set_installed(key.lower() in installed_lower)
        return False

    def _install_spec(self, key):
        """The fisher install argument for a row key (overridden where they differ)."""
        return key

    def _on_toggle(self, row, want_on):
        row.set_loading(True)
        self._set_status("")

        def on_done(result):
            GLib.idle_add(self._toggle_finished, row, want_on, result)

        if want_on:
            ftt_fisher.install_async(self._install_spec(row.plugin), on_done, snapshot=True)
        else:
            ftt_fisher.remove_async(row.plugin, on_done, snapshot=True)

    def _toggle_finished(self, row, want_on, result):
        row.set_loading(False)
        if result.ok:
            row.set_installed(want_on)
            message = _("Installed {plugin}.") if want_on else _("Removed {plugin}.")
            self._set_status(message.format(plugin=row.plugin))
        else:
            row.set_installed(not want_on)
            detail = result.message or _("see terminal for details")
            self._set_status(_("Could not change {plugin}: {detail}").format(plugin=row.plugin, detail=detail),
                             error=True)
        return False


# ── Plugins tab ──────────────────────────────────────────────────────────────


class PluginsTab(_FisherTab):
    """Plugins tab — toggle the consensus fisher plugins (M1)."""

    def __init__(self):
        super().__init__()
        self.widget = self._build()

    def _build(self):
        if not ftt_fisher.is_fisher_available():
            return _notice(_("fisher is not available"), _("Install it with:  sudo pacman -S fisher"))

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        for side in ("top", "bottom", "start", "end"):
            getattr(box, f"set_margin_{side}")(16)

        box.append(
            _intro(
                _("Toggle a plugin to install or remove it with fisher. "
                  "Your fish config is backed up before the first change.")
            )
        )

        listbox = Gtk.ListBox()
        listbox.set_selection_mode(Gtk.SelectionMode.NONE)
        listbox.add_css_class("plugin-list")
        for plugin, description in _PLUGINS:
            row = _PluginRow(plugin, description, self._on_toggle)
            self._rows[plugin] = row
            listbox.append(row.widget)
        box.append(listbox)

        box.append(self._init_status())

        self._refresh_states()
        return box


# ── ANSI → Pango (prompt samples) ────────────────────────────────────────────


_ANSI_BASIC = {
    30: "#000000", 31: "#cc0000", 32: "#4e9a06", 33: "#c4a000",
    34: "#3465a4", 35: "#75507b", 36: "#06989a", 37: "#d3d7cf",
    90: "#555753", 91: "#ef2929", 92: "#8ae234", 93: "#fce94f",
    94: "#729fcf", 95: "#ad7fa8", 96: "#34e2e2", 97: "#eeeeec",
}
_ANSI_RE = re.compile(r"\x1b\[([0-9;]*)m")
# CSI sequences that aren't colour (cursor/erase like \x1b[J, \x1b[2K) — strip them.
_NON_SGR_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-ln-z]")
_XTERM_STEPS = (0, 95, 135, 175, 215, 255)


def _xterm256(n):
    """Map an xterm-256 colour index to '#rrggbb'."""
    if n < 16:
        return _ANSI_BASIC.get(30 + n if n < 8 else 90 + n - 8, "#000000")
    if n < 232:
        n -= 16
        r, g, b = _XTERM_STEPS[n // 36], _XTERM_STEPS[(n // 6) % 6], _XTERM_STEPS[n % 6]
        return f"#{r:02x}{g:02x}{b:02x}"
    v = 8 + 10 * (n - 232)
    return f"#{v:02x}{v:02x}{v:02x}"


def _ansi_span(text, state):
    esc = GLib.markup_escape_text(text)
    attrs = []
    if state["fg"]:
        attrs.append(f"foreground='{state['fg']}'")
    if state["bg"]:
        attrs.append(f"background='{state['bg']}'")
    if state["bold"]:
        attrs.append("font_weight='bold'")
    return f"<span {' '.join(attrs)}>{esc}</span>" if attrs else esc


def _ansi_apply(codes, state):
    parts = [int(c) for c in codes.split(";") if c != ""] or [0]
    i = 0
    while i < len(parts):
        code = parts[i]
        if code == 0:
            state.update(fg=None, bg=None, bold=False)
        elif code == 1:
            state["bold"] = True
        elif code == 22:
            state["bold"] = False
        elif code == 39:
            state["fg"] = None
        elif code == 49:
            state["bg"] = None
        elif code in (38, 48) and parts[i + 1 : i + 2] == [2] and i + 4 < len(parts):
            state["fg" if code == 38 else "bg"] = "#{:02x}{:02x}{:02x}".format(*parts[i + 2 : i + 5])
            i += 4
        elif code in (38, 48) and parts[i + 1 : i + 2] == [5] and i + 2 < len(parts):
            state["fg" if code == 38 else "bg"] = _xterm256(parts[i + 2])
            i += 2
        elif code in _ANSI_BASIC:
            state["fg"] = _ANSI_BASIC[code]
        elif 40 <= code <= 47 or 100 <= code <= 107:
            state["bg"] = _ANSI_BASIC[code - 10]
        i += 1


def _ansi_to_markup(text):
    """Convert ANSI-coloured terminal text to Pango markup (fg/bg + bold)."""
    state = {"fg": None, "bg": None, "bold": False}
    out = []
    pos = 0
    for match in _ANSI_RE.finditer(text):
        chunk = text[pos : match.start()]
        if chunk:
            out.append(_ansi_span(chunk, state))
        _ansi_apply(match.group(1), state)
        pos = match.end()
    if text[pos:]:
        out.append(_ansi_span(text[pos:], state))
    return "".join(out)


def _prompt_sample_markup(raw):
    """Markup for a `fish_config prompt show` sample (the line after the name header)."""
    lines = raw.splitlines()
    sample = lines[1] if len(lines) > 1 else (lines[0] if lines else "")
    return f"<tt><span background='#1d1f21'> {_ansi_to_markup(sample)} </span></tt>"


# ── Prompt tab ───────────────────────────────────────────────────────────────


class PromptTab(_StatusMixin):
    """Prompt tab — choose one prompt: default, a built-in style, or a framework (M1).

    fish has a single prompt slot, so the options are a mutually-exclusive radio
    group. Applying one removes any other framework and sets the chosen prompt,
    so the selection honestly reflects the one active prompt.
    """

    def __init__(self):
        self._prefs = ftt_config.load_prefs()
        self._specs = {key: spec for key, spec, _ in _PROMPT_FRAMEWORKS}
        self._radios = {}
        self._group_first = None
        self._builtin_names = []
        self._cards = {}
        self._sample_labels = {}
        self._selected_builtin = None
        self._stack = None
        self._param_entries = {}
        self._apply_btn = None
        self._starship_cards = {}
        self._starship_preview_labels = {}
        self._current_starship = None
        self._status = None
        self._status_timeout = 0
        self.widget = self._build()

    def _add_radio(self, container, rid, label, sensitive=True):
        radio = Gtk.CheckButton(label=label)
        radio.set_margin_top(4)
        radio.set_margin_bottom(4)
        radio.set_margin_start(8)
        radio.set_margin_end(8)
        if self._group_first is None:
            self._group_first = radio
        else:
            radio.set_group(self._group_first)
        radio.set_sensitive(sensitive)
        radio.connect("toggled", self._on_radio_toggled, rid)
        self._radios[rid] = radio
        if container is not None:
            container.append(radio)
        return radio

    def _on_radio_toggled(self, button, rid):
        if not button.get_active():
            return
        if self._stack is not None:
            self._stack.set_visible_child_name(rid)
        self._refresh_card_highlight()

    def _refresh_card_highlight(self):
        # A card is only marked current when "Built-in" is the active choice, so a
        # built-in card never looks selected while a framework is.
        active = self._radios["builtin"].get_active()
        for name, card in self._cards.items():
            if active and name == self._selected_builtin:
                card.add_css_class("theme-current")
            else:
                card.remove_css_class("theme-current")

    def _build(self):
        fisher = ftt_fisher.is_fisher_available()
        self._builtin_names = ftt_prompt.list_builtin()

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        for side in ("top", "bottom", "start", "end"):
            getattr(box, f"set_margin_{side}")(16)

        self._init_status()
        box.append(_section(_("Prompt")))
        box.append(
            _intro(
                _("Choose one prompt. fish has a single prompt slot, so applying one "
                  "removes any other framework and makes this your prompt.")
            )
        )

        group = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        group.add_css_class("plugin-list")
        self._add_radio(group, "builtin", _("Built-in — fish's bundled styles"), sensitive=bool(self._builtin_names))
        for key, _spec, desc in _PROMPT_FRAMEWORKS:
            name = key.rsplit("/", 1)[-1].capitalize()
            self._add_radio(
                group, f"framework:{key}", _("{name} — {description}").format(name=name, description=desc),
                sensitive=fisher
            )
        self._add_radio(group, "starship", _("Starship — fast, customisable cross-shell prompt (pacman)"))
        box.append(group)

        self._apply_btn = Gtk.Button(label=_("Apply prompt"))
        self._apply_btn.add_css_class("suggested-action")
        self._apply_btn.set_halign(Gtk.Align.START)
        self._apply_btn.connect("clicked", self._apply_prompt)
        box.append(self._apply_btn)

        if not fisher:
            note = _intro(_("fisher is not available — install it (sudo pacman -S fisher) to use prompt frameworks."))
            note.add_css_class("muted")
            box.append(note)

        box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        box.append(self._build_stack())

        box.append(self._status)
        self._restore_selection()
        self._load_samples()

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_vexpand(True)
        scroller.set_child(box)
        return scroller

    def _build_stack(self):
        # One interchangeable block: the built-in gallery, or a framework's info.
        self._stack = Gtk.Stack()
        self._stack.set_hhomogeneous(False)
        self._stack.set_vhomogeneous(False)
        self._stack.add_named(self._build_gallery_page(), "builtin")
        for key, _spec, _desc in _PROMPT_FRAMEWORKS:
            # The framework key is its GitHub owner/repo, so link to it like Starship.
            info = _FRAMEWORK_INFO.get(key, _FRAMEWORK_INFO_DEFAULT)
            more = GLib.markup_escape_text(_("More:"))
            info += f"\n\n<b>{more}</b> <a href='https://github.com/{key}'>github.com/{key}</a>"
            self._stack.add_named(self._build_framework_page(key, info), f"framework:{key}")
        self._stack.add_named(self._build_starship_page(), "starship")
        return self._stack

    def _build_framework_page(self, key, info_markup):
        # Info panel plus, where the framework has no wizard, its parameter controls;
        # Tide instead gets a button that launches its own `tide configure` wizard.
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        page.append(self._info_page(info_markup))
        if key == "IlanCosman/tide":
            page.append(self._build_tide_configure())
        elif key in _FRAMEWORK_CONTROLS:
            prefs_key, name, controls = _FRAMEWORK_CONTROLS[key]
            page.append(self._build_param_controls(key, prefs_key, name, controls))
        return page

    def _build_tide_configure(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.append(
            _intro(
                _("Tide configures itself through an interactive wizard, not variables. "
                  "Install it with Apply prompt above, then launch the wizard here.")
            )
        )
        button = Gtk.Button(label=_("Run tide configure"))
        button.set_halign(Gtk.Align.START)
        button.connect("clicked", self._run_tide_configure)
        box.append(button)
        return box

    def _run_tide_configure(self, _btn):
        self._set_status(_("Launching tide configure…"))
        # Interactive wizard in a visible terminal; guard on Tide actually being installed.
        command = "type -q tide; and tide configure; or echo 'Install Tide first: use Apply prompt above.'"
        ftt_fisher.run_async(command, lambda result: GLib.idle_add(self._tide_configure_done, result), snapshot=False)

    def _tide_configure_done(self, result):
        if result.ok:
            self._set_status(_("tide configure finished. Open a new shell to see changes."))
        else:
            self._set_status(_("Could not run tide configure — see the terminal."), error=True)
        return False

    def _build_param_controls(self, key, prefs_key, name, controls):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.append(
            _intro(
                _("Set the common {name} variables, then Apply — this makes {name} your prompt "
                  "(installing it if needed) and writes these values. Colours are fish colours — "
                  "a name (blue, brgreen, normal) or a hex code (5f5f00); leave blank for the default.")
                .format(name=name)
            )
        )
        grid = Gtk.Grid()
        grid.set_row_spacing(6)
        grid.set_column_spacing(10)
        saved = self._prefs.get(prefs_key, {})
        entries = {}
        for row, (suffix, label, placeholder, is_color) in enumerate(controls):
            caption = Gtk.Label(label=label, xalign=0)
            entry = Gtk.Entry()
            entry.set_placeholder_text(placeholder)
            entry.set_hexpand(True)
            entry.set_text(saved.get(suffix, ""))
            # The symbol field pairs the entry with a glyph quick-pick; colours are plain.
            field = self._symbol_field(entry) if suffix == "symbol_prompt" else entry
            grid.attach(caption, 0, row, 1, 1)
            grid.attach(field, 1, row, 1, 1)
            entries[suffix] = (entry, is_color)
        self._param_entries[prefs_key] = entries
        box.append(grid)
        button = Gtk.Button(label=_("Apply {name} settings").format(name=name))
        button.add_css_class("suggested-action")
        button.set_halign(Gtk.Align.START)
        button.connect("clicked", lambda _b: self._apply_framework_params(key, prefs_key, name))
        box.append(button)
        return box

    def _symbol_field(self, entry):
        # Free-text entry plus a dropdown that inserts a common glyph (pick-or-type).
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        picker = Gtk.DropDown.new_from_strings([_("Pick…"), *_SYMBOL_PRESETS])
        picker.set_valign(Gtk.Align.CENTER)
        picker.set_tooltip_text(_("Insert a common prompt symbol"))
        picker.connect("notify::selected", self._on_symbol_picked, entry)
        box.append(entry)
        box.append(picker)
        return box

    def _on_symbol_picked(self, dropdown, _param, entry):
        index = dropdown.get_selected()
        if index > 0:
            entry.set_text(_SYMBOL_PRESETS[index - 1])
            dropdown.set_selected(0)  # reset so it behaves like an insert menu

    def _apply_framework_params(self, key, prefs_key, _name):
        entries = self._param_entries.get(prefs_key, {})
        values = {}
        for suffix, (entry, is_color) in entries.items():
            text = entry.get_text().strip()
            if is_color and text.startswith("#"):
                text = text[1:]  # set_color wants a bare hex code, no leading '#'
            if text:
                values[suffix] = text
        # Persist the framework's variables, then make it the active prompt: applying
        # settings switches (and installs) the prompt so the values are actually used.
        # _do_prompt_apply reloads prefs, so it writes the block with these values.
        ftt_config.update_prefs({prefs_key: values})
        self._radios[f"framework:{key}"].set_active(True)
        self._do_prompt_apply(("framework", self._specs[key]), f"framework:{key}", None)

    def _info_page(self, markup):
        info = Gtk.Label(xalign=0, yalign=0)
        info.add_css_class("info-panel")
        info.set_wrap(True)
        info.set_markup(markup)
        info.connect("activate-link", _open_link)  # open repo/doc links in the browser
        return info

    def _build_starship_page(self):
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        page.append(self._info_page(_STARSHIP_INFO))

        names = _starship_presets()
        if not names:
            return page

        page.append(
            _intro(
                _("Click a preset to apply it — writes ~/.config/starship.toml (backed up first). "
                  "Some presets need a Nerd Font to render their icons.")
            )
        )
        self._current_starship = self._prefs.get("current_starship_preset")
        flow = Gtk.FlowBox()
        flow.set_selection_mode(Gtk.SelectionMode.NONE)
        flow.set_max_children_per_line(3)
        flow.set_column_spacing(10)
        flow.set_row_spacing(10)
        flow.set_homogeneous(True)
        for name in names:
            card = self._make_starship_card(name)
            self._starship_cards[name] = card
            flow.append(card)
        page.append(flow)
        self._load_starship_previews(names)
        return page

    def _make_starship_card(self, name):
        button = Gtk.Button()
        button.add_css_class("theme-card")
        if name == self._current_starship:
            button.add_css_class("theme-current")
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        preview = Gtk.Label(xalign=0)
        preview.add_css_class("theme-preview")
        preview.set_ellipsize(3)  # Pango.EllipsizeMode.END
        preview.set_max_width_chars(34)
        preview.set_markup(f"<tt><span background='#1d1f21'> {GLib.markup_escape_text(name)} … </span></tt>")
        self._starship_preview_labels[name] = preview
        content.append(preview)
        label = Gtk.Label(label=name, xalign=0)
        label.add_css_class("plugin-name")
        label.set_ellipsize(3)
        content.append(label)
        button.set_child(content)
        button.connect("clicked", lambda _b, n=name: self._apply_starship_preset(n))
        return button

    def _load_starship_previews(self, names):
        def worker():
            for name in names:
                markup = _starship_card_markup(_starship_preview(name))
                GLib.idle_add(self._set_starship_preview, name, markup)

        threading.Thread(target=worker, daemon=True).start()

    def _set_starship_preview(self, name, markup):
        label = self._starship_preview_labels.get(name)
        if label is not None:
            label.set_markup(markup)
        return False

    def _apply_starship_preset(self, name):
        if name == _KIRO_PRESET:
            apply_cmd = f"cp -f '{_KIRO_STARSHIP_TOML}' '{_STARSHIP_CONFIG}'"
        else:
            apply_cmd = f"starship preset {name} -o '{_STARSHIP_CONFIG}' --force"
        # Back up an existing toml first, then write the chosen preset.
        backup = f"test -f '{_STARSHIP_CONFIG}'; and cp -f '{_STARSHIP_CONFIG}' '{_STARSHIP_CONFIG}.ftt-bak'"
        self._set_status(_("Applying Starship preset '{name}'…").format(name=name))

        def on_done(result):
            GLib.idle_add(self._starship_preset_done, name, result)

        ftt_fisher.run_async(f"{backup}; {apply_cmd}", on_done, snapshot=False)

    def _starship_preset_done(self, name, result):
        if result.ok:
            if self._current_starship in self._starship_cards:
                self._starship_cards[self._current_starship].remove_css_class("theme-current")
            if name in self._starship_cards:
                self._starship_cards[name].add_css_class("theme-current")
            self._current_starship = name
            self._prefs = ftt_config.update_prefs({"current_starship_preset": name})
            self._set_status(_("Starship preset '{name}' applied. Open a new shell to see it.").format(name=name))
        else:
            detail = result.message or _("see terminal")
            self._set_status(_("Could not apply preset: {detail}").format(detail=detail), error=True)
        return False

    def _build_gallery_page(self):
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        page.append(
            _intro(
                _("Built-in styles ship with fish — zero dependencies. Click a card, then "
                  "Apply. The 'default' card is fish's plain prompt.")
            )
        )
        if not self._builtin_names:
            note = _intro(_("No built-in prompts found."))
            note.add_css_class("muted")
            page.append(note)
            return page
        flow = Gtk.FlowBox()
        flow.set_selection_mode(Gtk.SelectionMode.NONE)
        flow.set_max_children_per_line(2)
        flow.set_column_spacing(10)
        flow.set_row_spacing(10)
        flow.set_homogeneous(True)
        for name in self._builtin_names:
            card = self._make_card(name)
            self._cards[name] = card
            flow.append(card)
        page.append(flow)
        return page

    def _make_card(self, name):
        button = Gtk.Button()
        button.add_css_class("theme-card")
        button.set_size_request(-1, 70)  # taller cards — room for the prompt preview
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        content.set_valign(Gtk.Align.CENTER)
        sample = Gtk.Label(xalign=0)
        sample.add_css_class("theme-preview")
        sample.set_ellipsize(3)  # Pango.EllipsizeMode.END
        sample.set_max_width_chars(44)  # wider than before, but lets two cards fit per row
        sample.set_markup(f"<tt><span background='#1d1f21'> {GLib.markup_escape_text(name)} … </span></tt>")
        self._sample_labels[name] = sample
        content.append(sample)
        label = Gtk.Label(label=name, xalign=0)
        label.add_css_class("plugin-name")
        label.set_ellipsize(3)
        content.append(label)
        button.set_child(content)
        button.connect("clicked", lambda _b, n=name: self._select_builtin(n))
        return button

    def _select_builtin(self, name):
        self._selected_builtin = name
        self._radios["builtin"].set_active(True)
        self._refresh_card_highlight()

    def _load_samples(self):
        def worker():
            for name in self._builtin_names:
                _rc, out, _err = ftt_fisher.run_fish(f"fish_config prompt show {name}")
                GLib.idle_add(self._set_sample, name, out)

        threading.Thread(target=worker, daemon=True).start()

    def _set_sample(self, name, raw):
        label = self._sample_labels.get(name)
        if label is not None and raw.strip():
            label.set_markup(_prompt_sample_markup(raw))
        return False

    def _restore_selection(self):
        # Which built-in card is selected (used whenever Built-in is active).
        card = self._prefs.get("current_builtin")
        if self._prefs.get("current_prompt") == "default":
            card = "default"
        if card not in self._builtin_names:
            card = "default" if "default" in self._builtin_names else (
                self._builtin_names[0] if self._builtin_names else None
            )
        self._selected_builtin = card

        # A framework prompt selects its radio; anything else falls back to Built-in.
        saved = self._prefs.get("current_prompt", "builtin")
        radio = self._radios.get(saved)
        if radio is None or not radio.get_sensitive():
            radio = self._radios["builtin"]
        radio.set_active(True)
        rid = next((r for r, b in self._radios.items() if b.get_active()), "builtin")
        self._stack.set_visible_child_name(rid)
        self._refresh_card_highlight()

    def _apply_prompt(self, _btn):
        rid = next((r for r, b in self._radios.items() if b.get_active()), "builtin")
        builtin_name = None
        if rid == "starship":
            choice, prompt_key = ("starship",), "starship"
        elif rid.startswith("framework:"):
            choice = ("framework", self._specs[rid.split(":", 1)[1]])
            prompt_key = rid
        else:
            if not self._selected_builtin:
                self._set_status(_("Pick a built-in style first."), error=True)
                return
            builtin_name = self._selected_builtin
            # The 'default' card is fish's plain prompt — a full reset, not a save.
            choice = ("default",) if builtin_name == "default" else ("builtin", builtin_name)
            prompt_key = "default" if builtin_name == "default" else "builtin"

        # Starship is a pacman package, not a fisher plugin — offer to install it.
        if rid == "starship" and not shutil.which("starship"):
            self._offer_starship_install(choice, prompt_key, builtin_name)
            return
        self._do_prompt_apply(choice, prompt_key, builtin_name)

    def _offer_starship_install(self, choice, prompt_key, builtin_name):
        dialog = Gtk.AlertDialog()
        dialog.set_modal(True)
        dialog.set_message(_("Install Starship?"))
        dialog.set_detail(
            _("Starship isn't installed. Install the starship package with pacman? "
              "(You'll be asked for your password in a terminal.)")
        )
        dialog.set_buttons([_("Cancel"), _("Install Starship")])
        dialog.set_cancel_button(0)
        dialog.set_default_button(1)
        dialog.choose(
            self.widget.get_root(), None,
            lambda dlg, res: self._starship_install_choice(dlg, res, choice, prompt_key, builtin_name),
        )

    def _starship_install_choice(self, dialog, result, choice, prompt_key, builtin_name):
        try:
            chosen = dialog.choose_finish(result)
        except GLib.Error:
            chosen = 0
        if chosen != 1:
            self._set_status(_("Starship not installed — pick another prompt or install it, then Apply."))
            return
        self._apply_btn.set_sensitive(False)
        self._set_status(_("Installing Starship…"))

        def on_done(res):
            GLib.idle_add(self._starship_installed, res, choice, prompt_key, builtin_name)

        ftt_fisher.run_async("sudo pacman -S --needed starship", on_done, snapshot=False)

    def _starship_installed(self, result, choice, prompt_key, builtin_name):
        if result.ok and shutil.which("starship"):
            self._do_prompt_apply(choice, prompt_key, builtin_name)
        else:
            self._apply_btn.set_sensitive(True)
            detail = result.message or _("see terminal")
            self._set_status(_("Could not install Starship: {detail}").format(detail=detail), error=True)
        return False

    def _do_prompt_apply(self, choice, prompt_key, builtin_name):
        self._apply_btn.set_sensitive(False)
        self._set_status(_("Applying prompt…"))
        frameworks = [(key, spec) for key, spec, _ in _PROMPT_FRAMEWORKS]
        is_starship = prompt_key == "starship"

        def worker():
            backup = ftt_fisher.ensure_snapshot()
            # Toggle the starship init line in the managed block — set when starship is
            # chosen, cleared for any other prompt — then run the prompt-switch command.
            prefs = ftt_config.load_prefs()
            prefs["starship"] = is_starship
            ftt_config.save_prefs(prefs)
            ftt_managed.write_block(ftt_managed.settings_from_prefs(prefs))
            ok, message = ftt_fisher.run_visibly(ftt_prompt.build_command(choice, frameworks))
            GLib.idle_add(self._prompt_applied, prompt_key, builtin_name, ftt_fisher.Result(ok, message, backup))

        threading.Thread(target=worker, daemon=True).start()

    def _prompt_applied(self, prompt_key, builtin_name, result):
        self._apply_btn.set_sensitive(True)
        if result.ok:
            updates = {"current_prompt": prompt_key}
            if builtin_name is not None:
                updates["current_builtin"] = builtin_name
            self._prefs = ftt_config.update_prefs(updates)
            self._set_status(_("Prompt applied. Open a new shell to see it."))
        else:
            detail = result.message or _("see terminal for details")
            self._set_status(_("Could not apply prompt: {detail}").format(detail=detail), error=True)
        return False


# ── Themes tab ───────────────────────────────────────────────────────────────


def _rgb(hex_color):
    """Convert '#rrggbb' (or '#rgb') to a (r, g, b) float tuple in 0..1."""
    h = hex_color.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    return tuple(int(h[i : i + 2], 16) / 255 for i in (0, 2, 4))


# fish_color keys shown as foreground bars in a swatch, in display order.
_SWATCH_BAR_KEYS = [
    "fish_color_command",
    "fish_color_param",
    "fish_color_quote",
    "fish_color_redirection",
    "fish_color_error",
    "fish_color_comment",
]

# Hover-preview sample line: (text, fish_color key or None to use 'normal').
_PREVIEW_TOKENS = [
    ("~/project", "fish_color_cwd"),
    (" ", None),
    ("ls", "fish_color_command"),
    (" ", None),
    ("-la", "fish_color_param"),
    (" ", None),
    ("|", "fish_color_redirection"),
    (" ", None),
    ("grep", "fish_color_command"),
    (" ", None),
    ('"foo"', "fish_color_quote"),
    ("   ", None),
    ("# note", "fish_color_comment"),
]


def _bar_colors(colors):
    """Pick the swatch foreground bar colours from a parsed colour dict."""
    normal = colors.get("fish_color_normal")
    out = []
    for key in _SWATCH_BAR_KEYS:
        color = colors.get(key) or normal
        if color:
            out.append(color)
    return out


def _preview_markup(background, colors):
    """Build Pango markup of a fish_config-show-style sample in a theme's colours."""
    bg = background or "#1d1f21"
    normal = colors.get("fish_color_normal", "#d3d7cf")

    def col(key):
        return colors.get(key, normal) if key else normal

    line1 = "".join(
        f"<span foreground='{col(key)}'>{GLib.markup_escape_text(text)}</span>"
        for text, key in _PREVIEW_TOKENS
    )
    line2 = (
    f"<span foreground='{col('fish_color_error')}'>{GLib.markup_escape_text(_('error:'))}</span> "
        f"<span foreground='{col('fish_color_autosuggestion')}'>"
        f"{GLib.markup_escape_text('press → to accept')}</span>"
    )
    return (
        f"<tt><span background='{bg}'>  {line1}  </span>\n"
        f"<span background='{bg}'>  {line2}  </span></tt>"
    )


def _swatch(background, colors, width=190, height=72):
    """Return (DrawingArea, update_fn); update_fn(bg, colors) recolours and redraws."""
    area = Gtk.DrawingArea()
    area.set_size_request(width, height)
    state = {"bg": background, "fgs": _bar_colors(colors)}

    def draw(_area, cr, w, h, _data=None):
        bg = _rgb(state["bg"]) if state["bg"] else (0.12, 0.12, 0.12)
        cr.set_source_rgb(*bg)
        cr.rectangle(0, 0, w, h)
        cr.fill()
        if state["fgs"]:
            pad = 12
            count = len(state["fgs"])
            bar_w = (w - 2 * pad) / count
            for i, color in enumerate(state["fgs"]):
                cr.set_source_rgb(*_rgb(color))
                cr.rectangle(pad + i * bar_w + 2, h * 0.45, bar_w - 4, h * 0.35)
                cr.fill()

    def update(bg, cols):
        state["bg"] = bg
        state["fgs"] = _bar_colors(cols)
        area.queue_draw()

    area.set_draw_func(draw)
    return area, update


def _tinty_swatch(background, bars, width=150, height=20):
    """Return a compact DrawingArea: a background tile with the accent colours as bars."""
    area = Gtk.DrawingArea()
    area.set_size_request(width, height)

    def draw(_area, cr, w, h, _data=None):
        cr.set_source_rgb(*(_rgb(background) if background else (0.12, 0.12, 0.12)))
        cr.rectangle(0, 0, w, h)
        cr.fill()
        if bars:
            bar_w = w / len(bars)
            for i, color in enumerate(bars):
                cr.set_source_rgb(*_rgb(color))
                cr.rectangle(i * bar_w, h * 0.35, bar_w, h * 0.45)
                cr.fill()

    area.set_draw_func(draw)
    return area


# Tinty filter dropdown options (first entry = no filter).
_TINTY_SYSTEMS = ["All systems", "base16", "base24", "tinted8"]
_TINTY_VARIANTS = ["All", "dark", "light"]


class ThemesTab(_StatusMixin):
    """Themes tab — gallery of fish_config colour themes with apply (M2)."""

    def __init__(self):
        self._prefs = ftt_config.load_prefs()
        self._current = self._prefs.get("current_theme")
        self._variant = self._prefs.get("theme_variant", "dark")
        self._cards = {}
        self._swatch_updaters = {}
        self._card_colors = {}
        self._all_colors = {}
        self._status = None
        self._busy = False
        self.widget = self._build()

    def _build(self):
        themes = ftt_theme.list_themes()
        if not themes:
            return _notice(_("No themes found"), _("fish_config theme list returned nothing."))
        self._all_colors = ftt_theme.parse_all_themes(themes, self._variant)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        for side in ("top", "bottom", "start", "end"):
            getattr(box, f"set_margin_{side}")(16)

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        header.append(_intro(_("Click a theme to apply it. Open a new shell to see the colours.")))
        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        header.append(spacer)

        variant_label = Gtk.Label(label=_("Variant:"))
        variant_label.set_tooltip_text(_("Light or dark for themes that ship both (catppuccin, ayu, …)"))
        header.append(variant_label)
        self._variant_dropdown = Gtk.DropDown.new_from_strings([_("Dark"), _("Light")])
        self._variant_dropdown.set_selected(_VARIANTS.index(self._variant) if self._variant in _VARIANTS else 0)
        self._variant_dropdown.connect("notify::selected", self._on_variant_changed)
        header.append(self._variant_dropdown)

        reset = Gtk.Button(label=_("Reset to default"))
        reset.connect("clicked", lambda _b: self._apply("default"))
        header.append(reset)
        box.append(header)

        flow = Gtk.FlowBox()
        flow.set_selection_mode(Gtk.SelectionMode.NONE)
        flow.set_max_children_per_line(4)
        flow.set_column_spacing(10)
        flow.set_row_spacing(10)
        flow.set_homogeneous(True)
        for name in themes:
            card = self._make_card(name)
            self._cards[name] = card
            flow.append(card)
        box.append(flow)

        box.append(self._init_status())

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_vexpand(True)
        scroller.set_child(box)
        return scroller

    def _make_card(self, name):
        _, colors = self._all_colors.get(name, (None, {}))
        background = self._fallback_bg()
        self._card_colors[name] = (background, colors)
        button = Gtk.Button()
        button.add_css_class("theme-card")
        if name == self._current:
            button.add_css_class("theme-current")

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        swatch, update = _swatch(background, colors)
        self._swatch_updaters[name] = update
        content.append(swatch)
        label = Gtk.Label(label=name)
        label.add_css_class("plugin-name")
        label.set_ellipsize(3)  # Pango.EllipsizeMode.END
        content.append(label)
        button.set_child(content)
        button.set_has_tooltip(True)
        button.connect("query-tooltip", self._on_card_tooltip, name)
        button.connect("clicked", lambda _b, n=name: self._apply(n))
        return button

    def _on_card_tooltip(self, _widget, _x, _y, _keyboard, tooltip, name):
        background, colors = self._card_colors.get(name, (None, {}))
        label = Gtk.Label()
        label.add_css_class("theme-preview")
        label.set_markup(_preview_markup(background, colors))
        for side in ("top", "bottom", "start", "end"):
            getattr(label, f"set_margin_{side}")(8)
        tooltip.set_custom(label)
        return True

    def _on_variant_changed(self, dropdown, _param):
        self._variant = _VARIANTS[dropdown.get_selected()]
        self._prefs = ftt_config.update_prefs({"theme_variant": self._variant})
        self._all_colors = ftt_theme.parse_all_themes(list(self._swatch_updaters), self._variant)
        background = self._fallback_bg()
        for name, update in self._swatch_updaters.items():
            _, colors = self._all_colors.get(name, (None, {}))
            self._card_colors[name] = (background, colors)
            update(background, colors)

    def _fallback_bg(self):
        """Swatch background, variant-appropriate — dump gives no per-theme background."""
        return "#e8e8e8" if self._variant == "light" else "#2b2b2b"

    def _apply(self, name):
        if self._busy:
            return
        self._busy = True
        self._set_status(_("Applying {name}…").format(name=name))

        def on_done(result):
            GLib.idle_add(self._apply_finished, name, result)

        ftt_theme.apply_async(name, on_done, snapshot=True, color_theme=self._variant)

    def _apply_finished(self, name, result):
        self._busy = False
        if result.ok:
            if self._current in self._cards:
                self._cards[self._current].remove_css_class("theme-current")
            if name in self._cards:
                self._cards[name].add_css_class("theme-current")
            self._current = name
            self._prefs = ftt_config.update_prefs({"current_theme": name})
            self._set_status(_("Theme '{name}' applied. Open a new shell to see it.").format(name=name))
        else:
            detail = result.message or _("see terminal for details")
            self._set_status(_("Could not apply {name}: {detail}").format(name=name, detail=detail), error=True)
        return False

# ── Palettes tab (tinty) ─────────────────────────────────────────────────────


class PalettesTab(_StatusMixin):
    """Palettes tab — base16/base24 terminal palettes via the tinty CLI."""

    def __init__(self):
        self._prefs = ftt_config.load_prefs()
        self._rows = {}
        self._current = None
        self._search = ""
        self._system = 0
        self._variant = 0
        self._listbox = None
        self._status = None
        self._busy = False
        self._content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        for side in ("top", "bottom", "start", "end"):
            getattr(self._content, f"set_margin_{side}")(16)
        self._render()
        self.widget = self._content

    # ── render (rebuilt after install/remove flips availability) ──────────────
    def _render(self):
        child = self._content.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._content.remove(child)
            child = nxt
        self._rows = {}

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        title = _section(_("Terminal palettes — base16 & base24 (via tinty)"))
        title.set_hexpand(True)
        header.append(title)
        if ftt_tinty.is_available():
            remove = Gtk.Button(label=_("Remove tinty"))
            remove.add_css_class("destructive-action")
            remove.connect("clicked", lambda _b: self._remove_tinty())
            header.append(remove)
        self._content.append(header)

        self._content.append(
            _intro(
                _("500+ palettes from tinted-theming. Applying one recolours your terminal's "
                "16-colour ANSI palette and background — affecting everything in the terminal "
                "(ls, git, vim …) — and re-applies in every new shell. It's a separate layer "
                "on top of the fish syntax theme on the Themes tab.")
            )
        )

        if not ftt_tinty.is_available():
            self._render_install()
        elif not ftt_tinty.list_schemes():
            self._render_sync()
        else:
            self._render_gallery()

        self._content.append(self._init_status())

    def _render_install(self):
        note = _intro(_("tinty isn't installed. Install it to add 500+ base16/base24 terminal palettes."))
        note.add_css_class("muted")
        self._content.append(note)
        install = Gtk.Button(label=_("Install tinty"))
        install.add_css_class("suggested-action")
        install.set_halign(Gtk.Align.START)
        install.connect("clicked", lambda _b: self._install_tinty())
        self._content.append(install)

    def _render_sync(self):
        # tinty is installed but its schemes aren't cloned yet (fresh install).
        note = _intro(_("tinty is installed, but its palettes haven't been downloaded yet."))
        note.add_css_class("muted")
        self._content.append(note)
        sync = Gtk.Button(label=_("Download palettes"))
        sync.add_css_class("suggested-action")
        sync.set_halign(Gtk.Align.START)
        sync.connect("clicked", lambda _b: self._sync_palettes())
        self._content.append(sync)

    def _render_gallery(self):
        # "Current" = what FIT actually keeps in config.fish (the managed flag + scheme),
        # not tinty's own last-applied — so it goes blank when a preset/remove drops the line.
        prefs = ftt_config.load_prefs()
        self._current = prefs.get("current_tinty_scheme") if prefs.get("tinty") else None

        filters = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        search = Gtk.SearchEntry()
        search.set_placeholder_text(_("Search palettes…"))
        search.set_hexpand(True)
        search.connect("search-changed", self._on_search)
        filters.append(search)
        system_dd = Gtk.DropDown.new_from_strings([_("All systems"), *_TINTY_SYSTEMS[1:]])
        system_dd.connect("notify::selected", self._on_system)
        filters.append(system_dd)
        variant_dd = Gtk.DropDown.new_from_strings([_("All"), _("Dark"), _("Light")])
        variant_dd.connect("notify::selected", self._on_variant)
        filters.append(variant_dd)
        self._content.append(filters)

        listbox = Gtk.ListBox()
        listbox.set_selection_mode(Gtk.SelectionMode.NONE)
        listbox.add_css_class("plugin-list")
        listbox.set_filter_func(self._filter)
        listbox.connect("row-activated", self._on_row_activated)
        for scheme in ftt_tinty.list_schemes():
            row = self._make_row(scheme)
            self._rows[scheme["id"]] = row
            listbox.append(row)
        self._listbox = listbox

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_vexpand(True)
        scroller.set_child(listbox)
        self._content.append(scroller)

    def _make_row(self, scheme):
        row = Gtk.ListBoxRow()
        row._scheme = scheme  # noqa: SLF001 — stash for filter/apply
        content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        for side in ("top", "bottom", "start", "end"):
            getattr(content, f"set_margin_{side}")(6)
        background, bars = ftt_tinty.swatch_colors(scheme["palette"])
        content.append(_tinty_swatch(background, bars))
        name = Gtk.Label(label=scheme["name"], xalign=0)
        name.add_css_class("plugin-name")
        name.set_hexpand(True)
        content.append(name)
        meta = Gtk.Label(label=f"{scheme['system']} · {scheme['variant']}", xalign=1)
        meta.add_css_class("plugin-desc")
        content.append(meta)
        row.set_child(content)
        if scheme["id"] == self._current:
            row.add_css_class("theme-current")
        return row

    # ── filtering ─────────────────────────────────────────────────────────────
    def _filter(self, row):
        scheme = row._scheme  # noqa: SLF001
        if self._search and self._search not in (scheme["name"] + scheme["id"]).lower():
            return False
        if self._system and scheme["system"] != _TINTY_SYSTEMS[self._system]:
            return False
        if self._variant and scheme["variant"] != _TINTY_VARIANTS[self._variant]:
            return False
        return True

    def _on_search(self, entry):
        self._search = entry.get_text().strip().lower()
        self._listbox.invalidate_filter()

    def _on_system(self, dropdown, _param):
        self._system = dropdown.get_selected()
        self._listbox.invalidate_filter()

    def _on_variant(self, dropdown, _param):
        self._variant = dropdown.get_selected()
        self._listbox.invalidate_filter()

    # ── apply a palette ───────────────────────────────────────────────────────
    def _on_row_activated(self, _listbox, row):
        self._apply(row._scheme)  # noqa: SLF001

    def _apply(self, scheme):
        if self._busy:
            return
        self._busy = True
        self._set_status(_("Applying {name}…").format(name=scheme["name"]))

        def on_done(result):
            GLib.idle_add(self._apply_finished, scheme, result)

        ftt_tinty.setup_and_apply_async(scheme["id"], on_done)

    def _apply_finished(self, scheme, result):
        self._busy = False
        if result.ok:
            if self._current in self._rows:
                self._rows[self._current].remove_css_class("theme-current")
            self._rows[scheme["id"]].add_css_class("theme-current")
            self._current = scheme["id"]
            # Persist across shells: set the tinty flag so the managed block emits
            # `tinty init` (safe with tinty's `scripts` hook — runs under sh, no fish
            # set -U, so no uvar-lock deadlock). Read-modify-write full prefs then rewrite
            # the whole block (never a partial dict — that would wipe greeting/abbreviations).
            prefs = ftt_config.update_prefs({"tinty": True, "current_tinty_scheme": scheme["id"]})
            ftt_managed.write_block(ftt_managed.settings_from_prefs(prefs))
            self._set_status(_("Palette '{name}' applied. Open a new shell to see it.").format(name=scheme["name"]))
        else:
            detail = result.message or _("see terminal for details")
            self._set_status(_("Could not apply {name}: {detail}").format(name=scheme["name"], detail=detail),
                             error=True)
        return False

    # ── install / sync / remove tinty itself ──────────────────────────────────
    def _install_tinty(self):
        # Install the package, then download schemes, then rebuild — one flow, so a
        # fresh box goes straight to a working gallery.
        if self._busy:
            return
        self._busy = True
        self._set_status(_("Installing tinty…"))
        ftt_tinty.install_package_async(lambda _r: GLib.idle_add(self._after_install))

    def _after_install(self):
        if not ftt_tinty.is_available():  # install declined / failed — back to the button
            return self._setup_finished()
        self._set_status(_("Downloading palettes…"))
        ftt_tinty.sync_async(lambda _r: GLib.idle_add(self._setup_finished))
        return False

    def _sync_palettes(self):
        if self._busy:
            return
        self._busy = True
        self._set_status(_("Downloading palettes…"))
        ftt_tinty.sync_async(lambda _r: GLib.idle_add(self._setup_finished))

    def _remove_tinty(self):
        if self._busy:
            return
        self._busy = True
        self._set_status(_("Removing tinty…"))
        ftt_tinty.remove_package_async(lambda _r: GLib.idle_add(self._removed_finished))

    def _removed_finished(self):
        # If tinty is actually gone, drop the `tinty init` line from config.fish too
        # (clear the flag + recorded scheme, then rewrite the managed block).
        if not ftt_tinty.is_available():
            prefs = ftt_config.update_prefs({"tinty": False, "current_tinty_scheme": None})
            ftt_managed.write_block(ftt_managed.settings_from_prefs(prefs))
        return self._setup_finished()

    def _setup_finished(self):
        self._busy = False
        self._render()  # availability/schemes changed — rebuild install ↔ sync ↔ gallery
        return False


# ── Settings tab ─────────────────────────────────────────────────────────────


# Default custom-greeting text, prefilled on first run.
_DEFAULT_GREETING = "Welcome to KIRO"

# ASCII-art tools for the custom greeting. "none" = plain echo. Each maps to a
# pacman package of the same name; botsay has no font/variant.
_GREETING_TOOLS = [_("None"), "figlet", "toilet", "cowsay", "botsay"]
_GREETING_TOOL_BY_INDEX = {0: "none", 1: "figlet", 2: "toilet", 3: "cowsay", 4: "botsay"}
_GREETING_INDEX_BY_TOOL = {"figlet": 1, "toilet": 2, "cowsay": 3, "botsay": 4}
_FIGLET_FONT_DIR = "/usr/share/figlet/fonts"
_TOILET_FONT_DIR = "/usr/share/figlet"  # toilet's own .tlf fonts live here
_COWFILE_DIR = "/usr/share/cowsay/cows"
_FIGLET_FONT_SKIP = {"mini", "mnemonic", "ivrit"}


def _figlet_fonts():
    """Installed figlet font names, 'standard' first."""
    try:
        names = sorted(
            f[:-4] for f in os.listdir(_FIGLET_FONT_DIR)
            if f.endswith(".flf") and f[:-4] not in _FIGLET_FONT_SKIP
        )
    except OSError:
        return ["standard"]
    if "standard" in names:
        names.remove("standard")
        names.insert(0, "standard")
    return names or ["standard"]


def _toilet_fonts():
    """toilet's own .tlf font names, a nice one first."""
    try:
        names = sorted(f[:-4] for f in os.listdir(_TOILET_FONT_DIR) if f.endswith(".tlf"))
    except OSError:
        return ["future"]
    for pref in ("future", "pagga", "emboss", "bigmono9"):
        if pref in names:
            names.remove(pref)
            names.insert(0, pref)
            break
    return names or ["future"]


def _cowfiles():
    """Installed cowsay cowfile names, 'default' first."""
    try:
        names = sorted(f[:-4] for f in os.listdir(_COWFILE_DIR) if f.endswith(".cow"))
    except OSError:
        return ["default"]
    if "default" in names:
        names.remove("default")
        names.insert(0, "default")
    return names or ["default"]


def _greeting_fonts(tool):
    """Font/variant list for a greeting tool, or [] for 'none'/'botsay'."""
    if tool == "figlet":
        return _figlet_fonts()
    if tool == "toilet":
        return _toilet_fonts()
    if tool == "cowsay":
        return _cowfiles()
    return []


class SettingsTab(_StatusMixin):
    """Settings tab — greeting and backup / restore (M3)."""

    def __init__(self):
        self._prefs = ftt_config.load_prefs()
        self._busy = False
        self._status = None
        self._custom_entry = None
        self._backup_dropdown = None
        self._greeting_radios = {}
        self._gen_tool = None
        self._gen_font = None
        self._gen_font_names = []
        self._gen_color = None
        self._gen_color_box = None
        self._with_fastfetch = None
        self.widget = self._build()

    def _build(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        for side in ("top", "bottom", "start", "end"):
            getattr(box, f"set_margin_{side}")(16)

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        header.append(_section(_("Greeting")))
        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        header.append(spacer)
        ff_btn = Gtk.Button(label=_("Open Fastfetch Tweak Tool"))
        ff_btn.set_valign(Gtk.Align.CENTER)
        if shutil.which("fastfetch-tweak-tool"):
            ff_btn.set_tooltip_text(_("Customise what fastfetch shows on launch"))
            ff_btn.connect("clicked", self._open_fastfetch_tool)
        else:
            ff_btn.set_sensitive(False)
            ff_btn.set_tooltip_text(_("fastfetch-tweak-tool is not installed"))
        header.append(ff_btn)
        box.append(header)
        box.append(self._build_greeting())

        apply_btn = Gtk.Button(label=_("Apply settings"))
        apply_btn.add_css_class("suggested-action")
        apply_btn.set_halign(Gtk.Align.START)
        apply_btn.connect("clicked", self._apply_settings)
        box.append(apply_btn)

        box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        box.append(_section(_("Backup & restore")))
        box.append(self._build_backup())

        box.append(self._init_status())

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_vexpand(True)
        scroller.set_child(box)
        return scroller

    def _build_greeting(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        saved = self._prefs.get("greeting", {})
        mode = saved.get("mode", "keep")

        first = None
        for key, label in (
            ("keep", _("System default")),
            ("off", _("No greeting")),
            ("fastfetch", _("Show fastfetch on launch")),
            ("custom", _("Custom text")),
        ):
            radio = Gtk.CheckButton(label=label)
            if first is None:
                first = radio
            else:
                radio.set_group(first)
            radio.set_active(mode == key)
            self._greeting_radios[key] = radio
            box.append(radio)

        self._custom_entry = Gtk.Entry()
        self._custom_entry.set_placeholder_text(_("Your greeting text"))
        self._custom_entry.set_text(saved.get("text", _DEFAULT_GREETING))
        box.append(self._custom_entry)

        art_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        art_label = Gtk.Label(label=_("ASCII art:"))
        art_label.set_valign(Gtk.Align.CENTER)
        art_row.append(art_label)
        self._gen_tool = Gtk.DropDown.new_from_strings(_GREETING_TOOLS)
        self._gen_tool.set_selected(_GREETING_INDEX_BY_TOOL.get(saved.get("tool", "none"), 0))
        self._gen_tool.connect("notify::selected", self._on_tool_changed)
        art_row.append(self._gen_tool)
        self._gen_font = Gtk.DropDown.new_from_strings([_("(none)")])
        self._gen_font.set_hexpand(True)
        art_row.append(self._gen_font)

        # Rainbow switch for every tool: botsay uses -c, the others pipe through lolcat.
        self._gen_color_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._gen_color = Gtk.Switch()
        self._gen_color.set_valign(Gtk.Align.CENTER)
        color_label = Gtk.Label(label=_("Rainbow colour"))
        color_label.set_valign(Gtk.Align.CENTER)
        self._gen_color_box.append(self._gen_color)
        self._gen_color_box.append(color_label)
        art_row.append(self._gen_color_box)
        box.append(art_row)

        hint = _intro(_("Renders the custom text as ASCII art. If the tool isn't installed, Apply offers to install it."))
        hint.add_css_class("muted")
        box.append(hint)

        self._with_fastfetch = Gtk.CheckButton(label=_("then show fastfetch below the text"))
        self._with_fastfetch.set_active(bool(saved.get("with_fastfetch")))
        box.append(self._with_fastfetch)

        self._refresh_fonts()
        return box

    def _current_tool(self):
        return _GREETING_TOOL_BY_INDEX.get(self._gen_tool.get_selected(), "none")

    def _on_tool_changed(self, *_args):
        # Picking an ASCII-art tool only makes sense for a custom greeting, so switch the
        # mode to "Custom text" — otherwise Apply ignores the art (mode != custom) and never
        # checks the tool is installed.
        if self._current_tool() != "none":
            self._greeting_radios["custom"].set_active(True)
        self._refresh_fonts()

    def _refresh_fonts(self):
        tool = self._current_tool()
        saved = self._prefs.get("greeting", {})
        # Rainbow switch for any real tool; font dropdown only for tools that have fonts.
        self._gen_color_box.set_visible(tool != "none")
        if tool != "none":
            self._gen_color.set_active(bool(saved.get("color")))
        fonts = _greeting_fonts(tool)
        self._gen_font_names = fonts
        self._gen_font.set_visible(bool(fonts))
        if fonts:
            self._gen_font.set_model(Gtk.StringList.new(fonts))
            self._gen_font.set_sensitive(True)
            if saved.get("font", "") in fonts:
                self._gen_font.set_selected(fonts.index(saved["font"]))

    def _open_fastfetch_tool(self, _btn):
        def worker():
            try:
                subprocess.Popen(["fastfetch-tweak-tool"])
            except OSError as exc:
                GLib.idle_add(
                    self._set_status, _("Could not open Fastfetch Tweak Tool: {error}").format(error=exc), True
                )

        threading.Thread(target=worker, daemon=True).start()

    def _build_backup(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)

        backup_now = Gtk.Button(label=_("Back up now"))
        backup_now.set_halign(Gtk.Align.START)
        backup_now.connect("clicked", self._backup_now)
        box.append(backup_now)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._backup_dropdown = Gtk.DropDown.new_from_strings(self._backup_names())
        self._backup_dropdown.set_hexpand(True)
        row.append(self._backup_dropdown)
        restore = Gtk.Button(label=_("Restore selected"))
        restore.connect("clicked", self._restore_selected)
        row.append(restore)
        box.append(row)
        return box

    def _backup_names(self):
        self._backups = ftt_fisher.list_backups()
        return [os.path.basename(p) for p in self._backups] or [_("(no backups yet)")]

    # ── actions ───────────────────────────────────────────────────────────
    def _collect_settings(self):
        mode = next((k for k, r in self._greeting_radios.items() if r.get_active()), "keep")
        tool = self._current_tool()
        font = self._gen_font_names[self._gen_font.get_selected()] if tool != "none" and self._gen_font_names else ""
        return {"greeting": {
            "mode": mode,
            "text": self._custom_entry.get_text(),
            "tool": tool,
            "font": font,
            "color": tool != "none" and self._gen_color.get_active(),
            "with_fastfetch": self._with_fastfetch.get_active(),
        }}

    def _missing_packages(self, greeting):
        """Packages a custom greeting needs but that aren't installed (tool + lolcat)."""
        if greeting["mode"] != "custom":
            return []
        tool = greeting.get("tool", "none")
        pkgs = []
        if tool != "none":
            pkgs.append(tool)
        # lolcat colours figlet/toilet/cowsay; botsay colours itself with -c.
        if greeting.get("color") and tool in ("figlet", "toilet", "cowsay"):
            pkgs.append("lolcat")
        return [p for p in pkgs if not shutil.which(p)]

    def _apply_settings(self, _btn):
        if self._busy:
            return
        greeting = self._collect_settings()["greeting"]
        missing = self._missing_packages(greeting)
        if missing:
            self._busy = True
            self._offer_install(missing, greeting)
            return
        self._do_apply(greeting)

    def _offer_install(self, packages, greeting):
        names = ", ".join(packages)
        dialog = Gtk.AlertDialog()
        dialog.set_modal(True)
        dialog.set_message(_("Install {packages}?").format(packages=names))
        dialog.set_detail(
            ngettext(
                "{packages} is not installed, so the greeting can't render fully. Install with pacman? "
                "(You'll be asked for your password in a terminal.)",
                "{packages} are not installed, so the greeting can't render fully. Install with pacman? "
                "(You'll be asked for your password in a terminal.)",
                len(packages),
            ).format(packages=names)
        )
        dialog.set_buttons([_("Cancel"), _("Install")])
        dialog.set_cancel_button(0)
        dialog.set_default_button(1)
        dialog.choose(self.widget.get_root(), None, lambda dlg, res: self._install_choice(dlg, res, packages, greeting))

    def _install_choice(self, dialog, result, packages, greeting):
        try:
            chosen = dialog.choose_finish(result)
        except GLib.Error:
            chosen = 0
        if chosen != 1:
            self._busy = False
            self._set_status(_("Greeting not applied — install the package or change the tool."))
            return
        self._set_status(_("Installing {packages}…").format(packages=" ".join(packages)))

        def on_done(res):
            GLib.idle_add(self._install_done, packages, greeting, res)

        ftt_fisher.run_async(f"sudo pacman -S --needed {' '.join(packages)}", on_done, snapshot=False)

    def _install_done(self, packages, greeting, result):
        self._busy = False
        still = [p for p in packages if not shutil.which(p)]
        if result.ok and not still:
            self._do_apply(greeting)
        elif result.ok:
            self._set_status(_("Still not found: {packages}.").format(packages=", ".join(still)), error=True)
        else:
            detail = result.message or _("see terminal")
            self._set_status(_("Could not install: {detail}").format(detail=detail), error=True)
        return False

    def _do_apply(self, greeting):
        self._busy = True
        # Read-modify-write from disk so a greeting apply never wipes the
        # abbreviations the Abbreviations tab wrote to the same managed block.
        prefs = ftt_config.load_prefs()
        prefs["greeting"] = greeting
        self._set_status(_("Applying settings…"))

        def on_done(result):
            GLib.idle_add(self._apply_finished, greeting, result)

        ftt_managed.apply_async(ftt_managed.settings_from_prefs(prefs), on_done)

    def _apply_finished(self, greeting, result):
        self._busy = False
        if result.ok:
            self._prefs = ftt_config.update_prefs({"greeting": greeting})
            self._refresh_backups()
            self._set_status(_("Settings applied. Open a new shell to see them."))
        else:
            self._set_status(_("Could not apply settings: {detail}").format(detail=result.message), error=True)
        return False

    def _backup_now(self, _btn):
        def worker():
            path = ftt_fisher.snapshot_now()
            GLib.idle_add(self._backup_done, path)

        threading.Thread(target=worker, daemon=True).start()

    def _backup_done(self, path):
        self._refresh_backups()
        if path:
            self._set_status(_("Backed up to {path}.").format(path=os.path.basename(path)))
        else:
            self._set_status(_("Nothing to back up (no fish config found)."), error=True)
        return False

    def _restore_selected(self, _btn):
        if not self._backups:
            self._set_status(_("No backup to restore."), error=True)
            return
        path = self._backups[self._backup_dropdown.get_selected()]
        self._set_status(_("Restoring {path}…").format(path=os.path.basename(path)))

        def worker():
            ftt_fisher.snapshot_now()
            try:
                ftt_fisher.restore_backup(path)
                GLib.idle_add(
                    self._set_status, _("Restored {path}. Open a new shell.").format(path=os.path.basename(path))
                )
            except OSError as exc:
                GLib.idle_add(self._set_status, _("Restore failed: {error}").format(error=exc), True)

        threading.Thread(target=worker, daemon=True).start()

    def _refresh_backups(self):
        names = self._backup_names()
        self._backup_dropdown.set_model(Gtk.StringList.new(names))


# ── Presets tab ──────────────────────────────────────────────────────────────


_GIT_ABBR_PLUGIN = "jhillyerd/plugin-git"

# Greeting mode → overview label.
_GREETING_LABELS = {"keep": N_("system default"), "off": N_("none"), "fastfetch": "fastfetch",
                    "custom": N_("custom")}

# Current-setup overview rows: (prefs/derived key, caption).
_OVERVIEW_ROWS = [
    ("prompt", _("Prompt")),
    ("theme", _("Theme")),
    ("palette", _("Palette")),
    ("plugins", _("Plugins")),
    ("greeting", _("Greeting")),
    ("abbr", _("Abbreviations")),
]


def _prompt_label(prefs):
    """Human label for the current prompt recorded in prefs."""
    rid = prefs.get("current_prompt", "default")
    if rid == "starship":
        return _("Starship")
    if rid == "builtin":
        return _("Built-in: {name}").format(name=prefs.get("current_builtin", "?"))
    if rid.startswith("framework:"):
        return rid.rsplit("/", 1)[-1].capitalize()
    return _("Default")


def _consensus_installed(installed):
    """Short names of the consensus plugins that are installed."""
    installed_lower = {p.lower() for p in installed}
    return [repo.rsplit("/", 1)[-1] for repo, _ in _PLUGINS if repo.lower() in installed_lower]


def _matched_preset(prefs, installed):
    """Name of the preset whose components match the current state, or None."""
    installed_lower = {p.lower() for p in installed}
    cur_prompt = prefs.get("current_prompt", "default")
    cur_theme = prefs.get("current_theme") or "default"
    cur_mode = prefs.get("greeting", {}).get("mode", "keep")
    for preset in ftt_presets.PRESETS:
        if cur_prompt != ftt_presets.preset_prompt_rid(preset):
            continue
        if cur_theme != preset.get("theme", "default"):
            continue
        if cur_mode != preset.get("greeting", {}).get("mode", "keep"):
            continue
        if all(pl.lower() in installed_lower for pl in preset.get("plugins", [])):
            return preset["name"]
    return None


class PresetsTab(_StatusMixin):
    """Presets tab — one-click shell looks that bundle prompt + plugins + theme (M4)."""

    def __init__(self):
        self._status = None
        self._status_timeout = 0
        self._apply_btns = []
        self._ov_labels = {}
        self._ov_badge = None
        self.widget = self._build()

    def _build(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        for side in ("top", "bottom", "start", "end"):
            getattr(box, f"set_margin_{side}")(16)

        box.append(self._build_overview())
        box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        box.append(_section(_("Presets")))
        box.append(
            _intro(
                _("One click sets a whole look — prompt, plugins, theme and greeting "
                  "together. Your fish config is backed up first.")
            )
        )

        listbox = Gtk.ListBox()
        listbox.set_selection_mode(Gtk.SelectionMode.NONE)
        listbox.add_css_class("plugin-list")
        for preset in ftt_presets.PRESETS:
            listbox.append(self._make_row(preset))
        box.append(listbox)

        box.append(self._init_status())

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_vexpand(True)
        scroller.set_child(box)
        # Refresh the overview each time the tab is shown — picks up changes
        # made on the other tabs since it was last visible.
        scroller.connect("map", self._refresh_overview)
        return scroller

    # ── current-setup overview ────────────────────────────────────────────
    def _build_overview(self):
        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        panel.add_css_class("info-panel")

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        header.append(_section(_("Current setup")))
        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        header.append(spacer)
        self._ov_badge = Gtk.Label(label="…", xalign=1)
        self._ov_badge.set_valign(Gtk.Align.CENTER)
        header.append(self._ov_badge)
        panel.append(header)

        grid = Gtk.Grid()
        grid.set_row_spacing(2)
        grid.set_column_spacing(12)
        for row, (key, caption) in enumerate(_OVERVIEW_ROWS):
            cap = Gtk.Label(label=caption, xalign=0)
            cap.add_css_class("info-label")
            value = Gtk.Label(label="…", xalign=0)
            value.add_css_class("plugin-desc")
            value.set_wrap(True)
            value.set_hexpand(True)
            grid.attach(cap, 0, row, 1, 1)
            grid.attach(value, 1, row, 1, 1)
            self._ov_labels[key] = value
        panel.append(grid)
        return panel

    def _refresh_overview(self, *_args):
        def worker():
            installed = ftt_fisher.list_installed()
            GLib.idle_add(self._fill_overview, installed)

        threading.Thread(target=worker, daemon=True).start()

    def _fill_overview(self, installed):
        prefs = ftt_config.load_prefs()
        consensus = _consensus_installed(installed)
        git_on = _GIT_ABBR_PLUGIN.lower() in {p.lower() for p in installed}
        count = len(prefs.get("abbreviations", []))
        palette = prefs.get("current_tinty_scheme") if prefs.get("tinty") else None
        self._ov_labels["prompt"].set_text(_prompt_label(prefs))
        self._ov_labels["theme"].set_text(prefs.get("current_theme") or "default")
        self._ov_labels["palette"].set_text(palette or "none")
        self._ov_labels["plugins"].set_text(", ".join(consensus) if consensus else _("none"))
        self._ov_labels["greeting"].set_text(
            _(_GREETING_LABELS.get(prefs.get("greeting", {}).get("mode", "keep"), N_("unchanged")))
        )
        abbr_summary = ngettext("{count} custom abbreviation", "{count} custom abbreviations", count)
        if git_on:
            abbr_summary += _(" · git set on")
        self._ov_labels["abbr"].set_text(abbr_summary.format(count=count))

        name = _matched_preset(prefs, installed)
        self._ov_badge.set_text(_("✓ matches {name}").format(name=_(name)) if name else _("Custom setup"))
        self._ov_badge.remove_css_class("status-line" if name is None else "muted")
        self._ov_badge.add_css_class("status-line" if name else "muted")
        return False

    def _make_row(self, preset):
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        for side in ("top", "bottom", "start", "end"):
            getattr(row, f"set_margin_{side}")(6)

        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        text.set_hexpand(True)
        name = Gtk.Label(label=_(preset["name"]), xalign=0)
        name.add_css_class("plugin-name")
        summary = Gtk.Label(label=_(preset["summary"]), xalign=0)
        summary.add_css_class("plugin-desc")
        summary.set_wrap(True)
        text.append(name)
        text.append(summary)

        button = Gtk.Button(label=_("Apply"))
        button.set_valign(Gtk.Align.CENTER)
        button.connect("clicked", lambda _b, p=preset: self._apply(p))
        self._apply_btns.append(button)

        row.append(text)
        row.append(button)
        return row

    def _apply(self, preset):
        dialog = Gtk.AlertDialog()
        dialog.set_modal(True)
        name = _(preset["name"])
        dialog.set_message(_("Apply the {name} preset?").format(name=name))
        dialog.set_detail(
            _("{summary}.\n\nThis installs plugins and sets your prompt, theme "
              "and greeting — your fish config is backed up first.").format(summary=_(preset["summary"]))
        )
        dialog.set_buttons([_("Cancel"), _("Apply")])
        dialog.set_cancel_button(0)
        dialog.set_default_button(1)
        dialog.choose(self.widget.get_root(), None, lambda dlg, res: self._confirm(dlg, res, preset))

    def _confirm(self, dialog, result, preset):
        try:
            chosen = dialog.choose_finish(result)
        except GLib.Error:
            chosen = 0
        if chosen != 1:
            return
        self._set_buttons(False)
        self._set_status(_("Applying the {name} preset…").format(name=_(preset["name"])))
        frameworks = [(key, spec) for key, spec, _ in _PROMPT_FRAMEWORKS]

        def on_done(res):
            GLib.idle_add(self._applied, preset, res)

        ftt_presets.apply_preset_async(preset, frameworks, on_done)

    def _applied(self, preset, result):
        self._set_buttons(True)
        if result.ok:
            self._refresh_overview()
            self._set_status(_("{name} preset applied. Open a new shell to see it.").format(name=_(preset["name"])))
        else:
            detail = result.message or _("see terminal for details")
            self._set_status(_("{name} preset failed: {detail}").format(name=_(preset["name"]), detail=detail),
                             error=True)
        return False

    def _set_buttons(self, sensitive):
        for button in self._apply_btns:
            button.set_sensitive(sensitive)


# ── Abbreviations tab ────────────────────────────────────────────────────────


def _parse_abbr_names(output):
    """Parse abbreviation names from `abbr --show` output (`abbr -a -- NAME 'VAL'`)."""
    names = []
    for line in output.splitlines():
        tokens = line.split()
        if "--" in tokens:
            idx = tokens.index("--")
            if idx + 1 < len(tokens):
                names.append(tokens[idx + 1])
    return names


_COLLISION_HINT = _("Already defined elsewhere (e.g. a plugin) — your version overrides it in new shells.")

# A sample of the most-used git abbreviations plugin-git installs (~100 total).
_GIT_CHEATSHEET = [
    ("g", "git"),
    ("gst", "git status"),
    ("ga", "git add"),
    ("gaa", "git add --all"),
    ("gapa", "git add --patch"),
    ("gc", "git commit -v"),
    ("gcam", "git commit -a -m"),
    ("gcan!", "git commit -v -a --no-edit --amend"),
    ("gco", "git checkout"),
    ("gcb", "git checkout -b"),
    ("gcom", "git checkout <default branch>"),
    ("gcl", "git clone"),
    ("gd", "git diff"),
    ("gf", "git fetch"),
    ("gfa", "git fetch --all --prune"),
    ("gl", "git pull"),
    ("gp", "git push"),
    ("gp!", "git push --force-with-lease"),
    ("gm", "git merge"),
    ("grb", "git rebase"),
    ("glog", "git log --oneline --graph"),
]


class _AbbrRow:
    """One editable abbreviation: name entry, expansion entry, delete button."""

    def __init__(self, name, expansion, on_delete, on_name_changed):
        self._on_delete = on_delete

        self.widget = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.widget.set_margin_top(4)
        self.widget.set_margin_bottom(4)
        self.widget.set_margin_start(6)
        self.widget.set_margin_end(6)

        self.name_entry = Gtk.Entry()
        self.name_entry.set_placeholder_text(_("name"))
        self.name_entry.set_text(name)
        self.name_entry.set_width_chars(12)
        self.name_entry.connect("changed", lambda _e: on_name_changed())

        self.expansion_entry = Gtk.Entry()
        self.expansion_entry.set_placeholder_text(_("expands to…"))
        self.expansion_entry.set_text(expansion)
        self.expansion_entry.set_hexpand(True)

        delete_btn = Gtk.Button.new_from_icon_name("edit-delete-symbolic")
        delete_btn.set_tooltip_text(_("Remove"))
        delete_btn.set_valign(Gtk.Align.CENTER)
        delete_btn.connect("clicked", lambda _b: self._on_delete(self))

        self.widget.append(self.name_entry)
        self.widget.append(self.expansion_entry)
        self.widget.append(delete_btn)

    def name(self):
        """Return the trimmed abbreviation name."""
        return self.name_entry.get_text().strip()

    def expansion(self):
        """Return the trimmed expansion text."""
        return self.expansion_entry.get_text().strip()

    def set_collision(self, warned):
        """Show or clear the inline 'overrides an existing abbreviation' warning."""
        pos = Gtk.EntryIconPosition.SECONDARY
        if warned:
            self.name_entry.set_icon_from_icon_name(pos, "dialog-warning-symbolic")
            self.name_entry.set_icon_tooltip_text(pos, _COLLISION_HINT)
        else:
            self.name_entry.set_icon_from_icon_name(pos, None)


class AbbrTab(_FisherTab):
    """Abbreviations tab — git-abbr plugin toggle plus a custom abbreviation editor."""

    GIT_PLUGIN = _GIT_ABBR_PLUGIN

    def __init__(self):
        super().__init__()
        self._prefs = ftt_config.load_prefs()
        self._abbr_rows = []
        self._rows_box = None
        self._apply_btn = None
        self._all_defined = set()
        self._managed_names = {a.get("name", "") for a in self._prefs.get("abbreviations", [])}
        self._busy = False
        self.widget = self._build()

    def _build(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        for side in ("top", "bottom", "start", "end"):
            getattr(box, f"set_margin_{side}")(16)

        box.append(_section(_("Git abbreviations")))
        box.append(
            _intro(
                _("Install a curated set of git abbreviations (oh-my-zsh style) — "
                  "gst → git status, gco → git checkout, and ~100 more — via fisher.")
            )
        )
        if ftt_fisher.is_fisher_available():
            listbox = Gtk.ListBox()
            listbox.set_selection_mode(Gtk.SelectionMode.NONE)
            listbox.add_css_class("plugin-list")
            row = _PluginRow(
                self.GIT_PLUGIN, _("oh-my-zsh-style git abbreviations (gst, gco, gp, …)"), self._on_toggle
            )
            self._rows[self.GIT_PLUGIN] = row
            listbox.append(row.widget)
            box.append(listbox)
        else:
            note = _intro(_("fisher is not available — install it (sudo pacman -S fisher) to add the git set."))
            note.add_css_class("muted")
            box.append(note)

        box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        box.append(_section(_("Your abbreviations")))
        box.append(
            _intro(
                _("Add your own. Abbreviations expand inline as you type — e.g. 'k' → 'kubectl'. "
                  "Names cannot contain spaces. Apply, then open a new shell to use them.")
            )
        )

        self._rows_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._rows_box.add_css_class("plugin-list")
        box.append(self._rows_box)
        for abbr in self._prefs.get("abbreviations", []):
            self._add_row(abbr.get("name", ""), abbr.get("expansion", ""))
        if not self._abbr_rows:
            self._add_row()

        buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        add_btn = Gtk.Button(label=_("Add abbreviation"))
        add_btn.connect("clicked", lambda _b: self._add_row())
        self._apply_btn = Gtk.Button(label=_("Apply abbreviations"))
        self._apply_btn.add_css_class("suggested-action")
        self._apply_btn.connect("clicked", self._apply)
        buttons.append(add_btn)
        buttons.append(self._apply_btn)
        buttons.set_halign(Gtk.Align.START)
        box.append(buttons)

        box.append(self._init_status())

        box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        box.append(self._build_cheatsheet())

        self._refresh_states()
        self._load_existing()

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_vexpand(True)
        scroller.set_child(box)
        return scroller

    def _build_cheatsheet(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.append(_section(_("Most-used git abbreviations")))
        note = _intro(
            _("A sample of what the toggle above installs — plugin-git ships ~100. "
              "They expand inline as you type, just like your own.")
        )
        note.add_css_class("muted")
        box.append(note)

        grid = Gtk.Grid()
        grid.set_row_spacing(3)
        grid.set_column_spacing(14)
        grid.add_css_class("info-panel")
        for i, (name, expansion) in enumerate(_GIT_CHEATSHEET):
            col = (i % 2) * 2
            abbr = Gtk.Label(label=name, xalign=0)
            abbr.add_css_class("plugin-name")
            exp = Gtk.Label(label=expansion, xalign=0)
            exp.add_css_class("plugin-desc")
            grid.attach(abbr, col, i // 2, 1, 1)
            grid.attach(exp, col + 1, i // 2, 1, 1)
        box.append(grid)
        return box

    # ── editor rows ───────────────────────────────────────────────────────
    def _add_row(self, name="", expansion=""):
        row = _AbbrRow(name, expansion, self._delete_row, self._refresh_collisions)
        self._abbr_rows.append(row)
        self._rows_box.append(row.widget)
        self._refresh_collisions()

    def _delete_row(self, row):
        self._abbr_rows.remove(row)
        self._rows_box.remove(row.widget)
        self._refresh_collisions()

    # ── collision detection ───────────────────────────────────────────────
    def _load_existing(self):
        def worker():
            _rc, out, _err = ftt_fisher.run_fish("abbr --show")
            GLib.idle_add(self._set_existing, _parse_abbr_names(out))

        threading.Thread(target=worker, daemon=True).start()

    def _set_existing(self, names):
        self._all_defined = set(names)
        self._refresh_collisions()
        return False

    def _refresh_collisions(self):
        external = self._all_defined - self._managed_names
        for row in self._abbr_rows:
            name = row.name()
            row.set_collision(bool(name) and name in external)

    def _toggle_finished(self, row, want_on, result):
        # Installing the git set adds ~100 abbreviations; refresh the warnings.
        super()._toggle_finished(row, want_on, result)
        self._load_existing()
        return False

    # ── apply ─────────────────────────────────────────────────────────────
    def _collect(self):
        """Validate the editor rows; return (rows, error) with error None on success."""
        rows = []
        seen = set()
        for row in self._abbr_rows:
            name, expansion = row.name(), row.expansion()
            if not name and not expansion:
                continue
            if not name or not expansion:
                return None, _("'{value}': both a name and an expansion are required.").format(
                    value=name or expansion
                )
            if any(c.isspace() for c in name):
                return None, _("'{name}': abbreviation names cannot contain spaces.").format(name=name)
            if "'" in name or "\\" in name:
                return None, _("'{name}': names cannot contain quotes or backslashes.").format(name=name)
            if name in seen:
                return None, _("'{name}' is listed twice — names must be unique.").format(name=name)
            seen.add(name)
            rows.append({"name": name, "expansion": expansion})
        return rows, None

    def _apply(self, _btn):
        if self._busy:
            return
        rows, error = self._collect()
        if error:
            self._set_status(error, error=True)
            return
        self._busy = True
        self._apply_btn.set_sensitive(False)
        prefs = ftt_config.load_prefs()
        prefs["abbreviations"] = rows
        self._set_status(_("Applying abbreviations…"))

        def on_done(result):
            GLib.idle_add(self._applied, rows, result)

        ftt_managed.apply_async(ftt_managed.settings_from_prefs(prefs), on_done)

    def _applied(self, rows, result):
        self._busy = False
        self._apply_btn.set_sensitive(True)
        if result.ok:
            self._prefs = ftt_config.update_prefs({"abbreviations": rows})
            self._managed_names = {r["name"] for r in rows}
            self._load_existing()
            count = len(rows)
            message = ngettext(
                "{count} abbreviation applied. Open a new shell to use it.",
                "{count} abbreviations applied. Open a new shell to use them.",
                count,
            )
            self._set_status(message.format(count=count))
        else:
            detail = result.message or _("see terminal for details")
            self._set_status(_("Could not apply: {detail}").format(detail=detail), error=True)
        return False


# ── Entry point ──────────────────────────────────────────────────────────────


# Funding channels — GitHub Sponsors first (~100% payout). Keep in sync with
# kiro-website .github/FUNDING.yml if those change.
_FUNDING = [
    ("GitHub Sponsors", "https://github.com/sponsors/erikdubois", _("best value — almost all goes to the project")),
    ("Ko-fi", "https://ko-fi.com/erikdubois", _("buy a coffee — one-off tip")),
    ("Patreon", "https://www.patreon.com/kiroproject", _("membership tiers + perks")),
    (_("YouTube membership"), "https://www.youtube.com/@ErikDubois/join", _("join on YouTube")),
    ("PayPal", "https://www.paypal.me/erikdubois", _("direct one-off")),
]


# Last resort when neither the default handler nor xdg-open opens a URL (same list as ATT's _KNOWN_BROWSERS).
_BROWSERS = ("firefox", "chromium", "brave", "librewolf", "vivaldi", "opera", "google-chrome-stable", "falkon",
             "qutebrowser", "epiphany", "thorium-browser")


def _open_url(_parent, url):
    # Not Gtk.UriLauncher: it asks the xdg-desktop-portal, which in a bare X11 WM session often has no working
    # OpenURI backend, and then nothing opens and nothing is reported (2026-12-17, Get Premium on Ko-fi on awesome).
    try:
        if Gio.AppInfo.launch_default_for_uri(url, None):
            return
    except GLib.Error as error:
        log.log_warn(f"No default browser opened {url}: {error.message}")
    threading.Thread(target=_open_url_fallback, args=(url,), daemon=True).start()


def _open_url_fallback(url):
    # xdg-open without a desktop waits for the browser it starts: still running after 5 s means it opened.
    for command in (["xdg-open", url], *([browser, url] for browser in _BROWSERS)):
        if not shutil.which(command[0]):
            continue
        try:
            process = subprocess.Popen(command, start_new_session=True, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if process.wait(timeout=5) == 0:
                return
        except subprocess.TimeoutExpired:
            return
        except OSError as error:
            log.log_warn(f"{command[0]} failed for {url}: {error}")
            continue
        log.log_warn(f"{command[0]} could not open {url}")
    log.log_error(f"No browser found to open {url}")


def _language_controls():
    """Build the header-row language dropdown, its Restart now button and the saved note."""
    codes = [None, *ftt_i18n.available()]
    labels = [_("System ({language})").format(language=ftt_i18n.name(ftt_i18n.SYSTEM))]
    labels.extend(ftt_i18n.name(code) for code in codes[1:])
    dropdown = Gtk.DropDown.new_from_strings(labels)
    dropdown.set_tooltip_text(_("Language"))
    dropdown.set_valign(Gtk.Align.CENTER)
    dropdown.set_selected(codes.index(ftt_i18n.chosen()))
    note = Gtk.Label(xalign=1, wrap=True, visible=False)
    note.set_margin_end(12)
    restart = Gtk.Button(label=_("Restart now"), visible=False)
    restart.set_valign(Gtk.Align.CENTER)

    def on_language_changed(_dropdown, _pspec):
        code = codes[dropdown.get_selected()]
        ftt_i18n.save_choice(code)
        changed = (code or ftt_i18n.SYSTEM) != (ftt_i18n.ACTIVE or ftt_i18n.SYSTEM)
        note.set_text(_("Saved. The app shows the new language when it starts again.") if changed else "")
        note.set_visible(changed)
        restart.set_visible(changed)

    def on_restart(_widget):
        argv = [sys.executable, os.path.abspath(sys.argv[0]), *sys.argv[1:]]
        ftt_i18n.restore_environment()
        os.execv(sys.executable, argv)

    dropdown.connect("notify::selected", on_language_changed)
    restart.connect("clicked", on_restart)
    return dropdown, note, restart


def _show_support_dialog(window):
    support_title = _("Support {product}").format(product="Kiro")
    dlg = Gtk.Window(title=support_title, transient_for=window, modal=True)
    dlg.set_default_size(440, -1)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
    for side in ("start", "end", "top", "bottom"):
        getattr(box, f"set_margin_{side}")(18)

    heading = Gtk.Label(xalign=0)
    heading.set_markup(f"<b>{GLib.markup_escape_text(support_title)}</b>")
    box.append(heading)

    intro = Gtk.Label(xalign=0)
    intro.add_css_class("info-label")
    intro.set_wrap(True)
    intro.set_max_width_chars(52)
    intro.set_label(
        _("Our tools are built by one person, for the community — and kept free. "
          "If {product} saves you time, a little support keeps the work going. "
          "Thank you for being here.").format(product="Fish Tweak Tool")
    )
    box.append(intro)

    for name, url, note in _FUNDING:
        btn = Gtk.Button()
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        label = Gtk.Label(xalign=0)
        label.set_markup(f"<b>{name}</b>")
        sub = Gtk.Label(label=note, xalign=0)
        sub.add_css_class("info-label")
        content.append(label)
        content.append(sub)
        btn.set_child(content)
        btn.connect("clicked", lambda _w, u=url: _open_url(dlg, u))
        box.append(btn)

    close = Gtk.Button(label=_("Close"))
    close.set_halign(Gtk.Align.END)
    close.connect("clicked", lambda _w: dlg.close())
    box.append(close)

    dlg.set_child(box)
    dlg.present()


def build(window, fish_version):
    """Populate the window with a header bar and the tabbed shell."""
    root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)

    header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    header.set_margin_start(12)
    header.set_margin_end(12)
    header.set_margin_top(10)
    header.set_margin_bottom(8)
    title = Gtk.Label(label="Fish Tweak Tool", xalign=0)
    title.set_name("title")
    title.set_hexpand(True)
    ver_text = f"fish v{fish_version}" if fish_version[:1].isdigit() else f"fish {fish_version}"
    lbl_version = Gtk.Label(label=ver_text)
    lbl_version.add_css_class("info-label")
    lbl_version.set_valign(Gtk.Align.CENTER)
    btn_support = Gtk.Button(label=_("♥ Support"))
    btn_support.set_tooltip_text(_("Support Kiro's development"))
    btn_support.add_css_class("support-button")
    btn_support.connect("clicked", lambda _w: _show_support_dialog(window))
    btn_quit = Gtk.Button(label=_("Quit"))
    btn_quit.connect("clicked", lambda _w: window.close())
    language_dropdown, language_note, btn_restart = _language_controls()
    header.append(title)
    header.append(lbl_version)
    header.append(language_dropdown)
    header.append(btn_restart)
    header.append(btn_support)
    header.append(btn_quit)
    root.append(header)
    root.append(language_note)
    root.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

    notebook = Gtk.Notebook()
    notebook.set_scrollable(True)
    notebook.set_vexpand(True)
    notebook.append_page(PresetsTab().widget, Gtk.Label(label=_("Presets")))
    notebook.append_page(PluginsTab().widget, Gtk.Label(label=_("Plugins")))
    notebook.append_page(PromptTab().widget, Gtk.Label(label=_("Prompt")))
    notebook.append_page(ThemesTab().widget, Gtk.Label(label=_("Themes")))
    notebook.append_page(PalettesTab().widget, Gtk.Label(label=_("Palettes")))
    notebook.append_page(AbbrTab().widget, Gtk.Label(label=_("Abbreviations")))
    notebook.append_page(SettingsTab().widget, Gtk.Label(label=_("Settings")))
    root.append(notebook)

    window.set_child(root)
    log.debug_print(f"GUI built (fish {fish_version})")

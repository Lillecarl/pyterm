"""
The screen: what a program has drawn, cell by cell.

**It parses and holds, and it draws nothing.** No I/O, no toolkit, and
no opinion about how a cell is spelled for a renderer. A cell holds an
`Appearance`, which is a model; `ptterm/style.py` spells one for
prompt_toolkit and `txterm/style.py` builds a `rich.style.Style` from
the same object, and neither reads a word the other wrote.

That is why this file is here and not in a widget. Lillecarl/pyterm#13.

It replaces the `Screen` of upstream pyte, which is gone. What was
different, and is now simply what this package does:
    - The cells live in a `Page`, one per screen, so a swap to the
      alternate screen carries the cells and the cursor together.
    - 256 colours, true colour, and colours a program names itself.
    - CPR, device attributes, and the other reports a program reads.
"""

from __future__ import annotations

from collections import defaultdict, namedtuple
from collections.abc import Callable, Iterable, Sequence
from dataclasses import replace
from typing import ClassVar, NamedTuple

from . import charsets as cs

# `Row` is read off the module where a row is made, so that a row
# `pyte_rs.install()` puts in its place is the one every page gets.
from . import page as page_module

# The same for the sixel size, which `pyte_rs.install()` replaces.
from . import sixel as sixel_module
from .cells import (
    _CHAR_CACHE,
    _ERASED_CACHE,
    _PROTECTED_CHAR_CACHE,
    CLUSTER_OPENERS,
    JOINERS,
    NARROW_JOINERS,
    PLAIN,
    PLAIN_APPEARANCE,
    Appearance,
    Cell,
    ErasedCell,
    ProtectedCell,
    Protection,
    Rendition,
    WrittenCell,
    appearance_of,
    character_width,
    joins,
    protection_of,
)
from .escape import DSR
from .extra_cursors import SUPPORTED, ExtraCommand, ExtraCursors, ExtraShape
from .images import (
    ASSUMED_CELL_HEIGHT,
    ASSUMED_CELL_WIDTH,
    GraphicsState,
)
from .keep import Keep
from .keys.encode import translate_key_data, translate_key_event
from .keys.events import (
    DEFAULT_KEY_PROFILE,
    FlagsMode,
    FormatOtherKeys,
    KeyboardFlag,
    KeyEvent,
    KeyModifierResource,
    KeyProfile,
    ModifyOtherKeys,
)
from .keys.flags import current_flags, deliverable_flags, popped, pushed, with_flags_set
from .kitty_clipboard import ClipboardRequest, KittyClipboard, answer_to
from .kitty_dnd import KittyDnd
from .modes import ONE_OF_A_GROUP, AnsiMode, ModeState, PrivateMode, flag_of
from .osc import (
    CLEAR_SCROLLBACK,
    COLOR_BASE,
    CURSOR_SHAPE,
    DYNAMIC_COLOR_CODES,
    DYNAMIC_COLOR_RESET_OFFSET,
    FIRST_SPECIAL_COLOR,
    FORWARDED_OSC,
    ITERM_CURSOR_SHAPES,
    REPORT_CELL_SIZE,
    SET_COLORS,
    SPECIAL_COLOR_NAMES,
    ColorBase,
    ColorOverrides,
    Osc,
    PointerShapes,
    asks_for_the_clipboard,
    parse_hyperlink,
    set_colors_of,
    tab_color_after,
    tab_color_of_hex,
)
from .page import (
    CursorPosition,
    HorizontalMargins,
    Margins,
    Page,
    Row,
)
from .parameters import (
    DEFAULT_CONFORMANCE_LEVEL,
    DEFAULT_CURSOR_STYLE,
    FIRST_PAGE_LENGTH,
    AttributeExtent,
    ConformanceLevel,
    CursorShape,
    EraseExtent,
    StatusDisplay,
    StatusLineType,
    WindowOp,
)
from .placeholders import PlaceholderRun, merge_runs, runs_in_line
from .program_status import QUERY, REPLY, ProgramStatuses, parse_report
from .reflow import first_row_to_lay_out, highest_row_held, lay_out
from .sequences.csi import Csi, CsiReport, CsiSequence, Marker, Parameter
from .sequences.escapes import Sharp
from .sequences.file_transfer import Malformed as MalformedTransfer
from .sequences.file_transfer import TransferCommand
from .sequences.kitty_clipboard import ClipboardPacket
from .sequences.kitty_clipboard import Status as ClipboardStatus
from .sequences.kitty_dnd import DndPacket
from .sequences.reports import (
    AttributesKind,
    CellSizeReport,
    ColorScheme,
    ColorSchemeReport,
    CursorPositionReport,
    DeviceAttributes,
    DeviceStatus,
    ExtraCursorColorsReport,
    ExtraCursorsReport,
    ExtraCursorsSupport,
    InBandSizeReport,
    KeyboardFlagsReport,
    KeyOptionReport,
    ModeReport,
    ScreenCellsReport,
    ScreenPixelsReport,
    StatusReport,
    TextAreaCellsReport,
    TextAreaPixelsReport,
)
from .sequences.strings import (
    CapabilityReport,
    ChecksumReport,
    OscString,
    SettingReport,
    StringReport,
    TitleKind,
    TitleReport,
    VersionReport,
)
from .sequences.text_sizing import Malformed as MalformedTextSize
from .sequences.text_sizing import TextSize
from .sgr import after_sgr, erased_appearance, parameters_of
from .surroundings import Surroundings
from .terminfo import (
    CAPABILITIES,
    DEVICE_EXTENSIONS,
    TERMINAL_VERSION,
    XTERM_PATCH_LEVEL,
    XTERM_TYPE,
)
from .text_sizes import DecLine, SizedBlock, TextSizes, graphemes
from .titles import Titles

__all__ = ("Screen",)


def _first_parameter(parameter: object) -> int:
    """
    One parameter as a number, whatever shape it arrived in.

    A parameter with colons in it arrives as a tuple of its
    subparameters, and the sequences that read this take no
    subparameter, so the first slot is the whole of it. An empty
    tuple is a parameter that was written and left blank.
    """
    if isinstance(parameter, tuple):
        return parameter[0] if parameter else 0
    return parameter


def _param(params: Sequence[object], index: int, default: int = 0) -> int:
    """
    Parameter `index`, or `default` when the program left it out.

    A parameter that arrives as None was written empty, and one past
    the end was not written at all (Lillecarl/pyterm#180). A sequence
    whose default is what it is reads the two the same way, which is
    most of them.
    """
    if index >= len(params):
        return default
    value = params[index]
    return default if value is None else value  # type: ignore[return-value]


def _four(params: tuple[int, ...], first: int) -> tuple[int, int, int, int]:
    """
    Four parameters, counting from `first`, with zero for a missing one.

    A sender drops the parameters it leaves at the default, so a
    command that names four corners can arrive with fewer. An empty
    parameter reads the same way, so a corner that is left out is zero
    whether the program wrote a semicolon for it or stopped early.
    """
    return (
        _param(params, first),
        _param(params, first + 1),
        _param(params, first + 2),
        _param(params, first + 3),
    )


# Custom Savepoint that also stores the rendition.
_Savepoint = namedtuple(
    "_Savepoint",
    [
        "cursor_x",
        # The row within the screen, not within the buffer.
        "cursor_y",
        "g_charsets",
        "gl",
        "origin",
        "rendition",
        # The marks that SPA and DECSCA set. They belong to the cursor,
        # the way the rendition does, so a save remembers them.
        "protection",
        # Whether the cursor was waiting to wrap. It is part of where
        # the cursor is -- one column past the last it wrote -- so a
        # save that folded it away made "ESC 7 ESC 8" move the screen.
        # Lillecarl/pyterm#90.
        "pending_wrap",
    ],
)


#: What "CSI ? s" and "CSI ? r" with no number save and bring back:
#: kitty's `copy_specific_modes` (kitty/screen.c), the modes whose change
#: moves nothing on the screen. kitty also takes DECARM (8), visibility
#: reports (2033), paste events (5522) and UTF-8 mouse (1005), which a
#: pane does not carry.
SAVED_WITHOUT_NUMBERS: tuple[AnsiMode | PrivateMode, ...] = (
    AnsiMode.LINE_FEED_NEW_LINE,
    AnsiMode.INSERT_REPLACE,
    PrivateMode.APPLICATION_CURSOR_KEYS,
    PrivateMode.REVERSE_VIDEO,
    PrivateMode.AUTOWRAP,
    PrivateMode.SHOW_CURSOR,
    PrivateMode.MOUSE_REPORTING,
    PrivateMode.BUTTON_EVENT_MOUSE,
    PrivateMode.ANY_EVENT_MOUSE,
    PrivateMode.FOCUS_EVENTS,
    PrivateMode.SGR_MOUSE,
    PrivateMode.URXVT_MOUSE,
    PrivateMode.SGR_PIXEL_MOUSE,
    PrivateMode.BRACKETED_PASTE,
    PrivateMode.COLOR_SCHEME_UPDATES,
    PrivateMode.INBAND_RESIZE,
)


class RegionCounts(NamedTuple):
    """
    The write counts of a scrolled region's rows, top first.

    `before` is what each row held just before the scroll, and `after`
    what it holds once the scroll is done. A reader moves what it drew
    for a row only when that matches `before`: a row written since the
    reader drew it holds something else, and the scroll's own writes
    would hide that write from a later count. A moved row then takes
    its new row's `after`.
    """

    before: tuple[int, ...]
    after: tuple[int, ...]


class LoggedScroll(NamedTuple):
    "Whole lines a scroll moved, as `Screen.scrolls` logs them for a reader."

    #: The region, in buffer rows.
    top: int
    bottom: int
    #: How far it moved, up positive.
    distance: int
    #: The counts of its rows, or None when a reader found the move itself.
    counts: RegionCounts | None
    #: Which scroll this is, so a reader sees one it missed.
    seq: int


def _draw_on_row(row: Row, x: int, chars: str, index: int, edge: int, cells: dict[str, Cell]) -> tuple[int, int, bool]:
    """
    Draw `chars` from `index` into `row` from column `x`, for as long as
    each one is a cell `cells` already holds, one column wide, and left
    of `edge`.

    Returns the column after the last one drawn, the index of the first
    character not drawn, and whether any cell changed. A cell that holds
    the same object already is left alone. `Screen.draw` calls this for
    the common run, and `pyte_rs` replaces it with Rust: it is the
    reference that kernel is held to. Lillecarl/pyterm#568.
    """
    changed = False
    count = len(chars)
    while index < count and x < edge:
        cell = cells.get(chars[index])
        if cell is None or cell.width != 1:
            break
        if row.get(x) is not cell:
            row[x] = cell
            changed = True
        x += 1
        index += 1
    return x, index, changed


class Screen:
    """
    Custom screen class. Most of the methods are called from a vt100 Pyte
    stream.

    The cells are stored in a :class:`Page`. A front end reads them and
    makes what its own toolkit draws: `ptterm/terminal.py` builds a
    `UIContent` of style strings and text.
    """

    #: The state that the alternate screen keeps for itself. The
    #: scrolling region is not in the list: it belongs to the terminal,
    #: so a region set on one screen holds on the other. xterm and
    #: kitty both work that way. The modes are not in it either, for the
    #: same reason: a soft reset on the alternate screen holds after it.
    #: Lillecarl/pyterm#908.
    swap_variables = [
        "gl",
        # The cursor that "ESC 7" saves belongs to one screen. A
        # restore on the alternate screen may not read the one that the
        # first screen holds.
        "savepoints",
        "g_charsets",
        "tabstops",
        "pointer_shapes",
        "data_buffer",
        # The floor of the buffer belongs to the buffer, so the two go
        # together. The alternate screen has a history of its own, and
        # it is usually empty.
        "history_floor",
        # The same: it says which rows of this buffer are laid out at
        # the width the screen has now.
        "reflow_floor",
        "pt_cursor_position",
        # The wait to wrap belongs to the cursor, so it travels with it.
        "pending_wrap",
        "max_y",
        # The continuation mark is not here. It belongs to the lines of
        # one screen, and it now rides on the rows themselves, so the
        # buffer carries it across a switch on its own.
        # Lillecarl/pyterm#136.
        #
        # The kitty keyboard protocol keeps separate flag stacks for the
        # main and the alternate screen. (Immutable tuple: safe to swap.)
        "kitty_flags_stack",
        # The graphics state is swapped by reference: the alternate
        # screen gets a fresh GraphicsState, the main screen one is
        # restored when leaving the alternate screen.
        "graphics",
        # The text at another size lies on the cells of one screen.
        "text_sizes",
    ]

    #: What a hot upgrade does with each attribute. `pyte.keep` says
    #: what the three words mean. The parked alternate-screen state is
    #: saved whole: a serializer that walks only the live attributes
    #: drops the screen that is not showing.
    KEEP: ClassVar[dict[str, Keep]] = {
        # The cells, the history and where the screen stands in them.
        "page": Keep.SAVED,
        "data_buffer": Keep.REBUILT,  # `page.data_buffer`, the same dict
        "_original_screen": Keep.SAVED,
        "_original_screen_vars": Keep.SAVED,
        "_alternate_screen": Keep.SAVED,
        "_alternate_screen_vars": Keep.SAVED,
        "lines": Keep.SAVED,
        "columns": Keep.SAVED,
        "max_y": Keep.SAVED,
        "history_floor": Keep.SAVED,
        "reflow_floor": Keep.SAVED,
        # Every hundredth line trims the history, so a loaded screen
        # trims on the line it would have.
        "_history_cleanup_counter": Keep.SAVED,
        # The cursor and what it carries.
        "pt_cursor_position": Keep.SAVED,
        "pending_wrap": Keep.SAVED,
        "savepoints": Keep.SAVED,
        "cursor_style": Keep.SAVED,
        "cursor_style_asked": Keep.SAVED,
        "margins": Keep.SAVED,
        "horizontal_margins": Keep.SAVED,
        "tabstops": Keep.SAVED,
        # Modes and character sets, the raw numbers included.
        "mode": Keep.SAVED,
        "saved_modes": Keep.SAVED,
        "saved_ansi_modes": Keep.SAVED,
        "gl": Keep.SAVED,
        "g_charsets": Keep.SAVED,
        "single_shift": Keep.SAVED,
        # The pen.
        "_rendition": Keep.SAVED,
        "_appearance": Keep.REBUILT,  # interned from `_rendition`
        "hyperlink": Keep.SAVED,
        "hyperlink_id": Keep.SAVED,
        "protection": Keep.SAVED,
        "last_character": Keep.SAVED,
        # What the program set and reads back.
        "kitty_flags_stack": Keep.SAVED,
        "key_modifier_options": Keep.SAVED,
        "key_format_options": Keep.SAVED,
        "titles": Keep.SAVED,
        "program_status": Keep.SAVED,
        "tab_color": Keep.SAVED,
        "colors": Keep.SAVED,
        "pointer_shapes": Keep.SAVED,
        "kitty_clipboard": Keep.SAVED,
        "kitty_dnd": Keep.SAVED,
        "extra_cursors": Keep.SAVED,
        "graphics": Keep.SAVED,
        "text_sizes": Keep.SAVED,
        "attribute_extent": Keep.SAVED,
        "active_display": Keep.SAVED,
        "status_line": Keep.SAVED,
        "conformance_level": Keep.SAVED,
        "seven_bit_controls": Keep.SAVED,
        "lines_per_screen": Keep.SAVED,
        # What the embedder sets, which it pushes again after a load.
        "color_base": Keep.REBUILT,
        "cell_width": Keep.REBUILT,
        "cell_height": Keep.REBUILT,
        "frames_drawn": Keep.SAVED,
        "keyboard_source_flags": Keep.REBUILT,
        "synthesize_key_events": Keep.REBUILT,
        "extended_keys_allowed": Keep.REBUILT,
        "other_keys_form": Keep.REBUILT,
        # The embedder's callbacks.
        "write_process_input": Keep.REBUILT,
        "bell_func": Keep.REBUILT,
        "get_history_limit": Keep.REBUILT,
        "osc_func": Keep.REBUILT,
        "resize_func": Keep.REBUILT,
        "may_resize": Keep.REBUILT,
        "surroundings_func": Keep.REBUILT,
        "clipboard_func": Keep.REBUILT,
        "rename_func": Keep.REBUILT,
        "dnd_func": Keep.REBUILT,
        "file_transfer_func": Keep.REBUILT,
        "version": Keep.REBUILT,
        # Caches of what the cells say.
        "_cell_caches": Keep.REBUILT,
        "_wide_chars": Keep.REBUILT,
        "_protected_chars": Keep.REBUILT,
        # What readers count changes by. A loaded screen has new
        # readers, and they start from nothing.
        "writes": Keep.DROPPED,
        "written_at": Keep.DROPPED,
        "everything_at": Keep.DROPPED,
        "scrolls": Keep.DROPPED,
        "scroll_seq": Keep.DROPPED,
    }

    def __init__(
        self,
        lines: int,
        columns: int,
        write_process_input: Callable[[str], None],
        bell_func: Callable[[], None] | None = None,
        get_history_limit: Callable[[], int] | None = None,
        osc_func: Callable[[str, str], None] | None = None,
        resize_func: Callable[[int | None, int | None], None] | None = None,
        may_resize: Callable[[], bool] | None = None,
        color_base: ColorBase | None = None,
        surroundings_func: Callable[[Surroundings], None] | None = None,
    ) -> None:
        bell_func = bell_func or (lambda: None)
        get_history_limit = get_history_limit or (lambda: 2000)
        osc_func = osc_func or (lambda code, param: None)
        # A pane cannot resize itself: it sits in a layout that somebody
        # else owns. So the ask goes out, and the embedder decides. With
        # no embedder the ask goes nowhere, which is the old answer.
        resize_func = resize_func or (lambda lines, columns: None)
        # Whether the embedder would grant such an ask, read at the time
        # of the ask and never cached: a person can turn it on and off
        # while a pane runs. With no embedder every ask is granted,
        # because nothing is in the way.
        may_resize = may_resize or (lambda: True)

        self._history_cleanup_counter = 0

        # How many times this screen has written a row, and the count at
        # which each row last changed. Together they say which rows a
        # reader has to draw again. `touch` says why the state is shaped
        # this way. Lillecarl/pyterm#128.
        self.writes = 0
        self.written_at: dict[int, int] = {}

        # The whole-line scrolls since the last reset, oldest first:
        # (first row, last row, distance, write count, sequence).
        # Rows are buffer rows, like `written_at`, and a positive
        # distance moves them up. A front end that keeps what it drew
        # per row rotates those rows instead of rebuilding them; the
        # counts say which of them still hold what it drew, and the
        # sequence says which scrolls a reader has missed, so a reader
        # that missed any rebuilds everything instead. Rectangle
        # scrolls inside left and right margins are not whole lines
        # and say nothing: their rows were touched, so they rebuild as
        # before. Lillecarl/pyterm#518.
        self.scrolls: list[LoggedScroll] = []
        self.scroll_seq = 0

        # The cells one draw asks for, by what they are made of. A
        # draw looks every character up by `(character, appearance,
        # marks)`, and building that key for every character of every
        # frame is tuple upon tuple for answers that do not change. An
        # appearance draws the same characters frame after frame, so
        # one small map per appearance answers them with one lookup,
        # and the shared cache is only asked for characters this
        # screen has not drawn yet. True colour names a new appearance
        # per pixel, so a crowd of them empties the whole memory
        # rather than growing it without end.
        self._cell_caches: dict[tuple[object, ...], dict[str, Cell]] = {}

        # The count that a row with no count of its own carries. A
        # reader reads it as the default of `written_at`, so it costs a
        # reader nothing. `touch_everything` says why it exists.
        self.everything_at = 0

        self.savepoints: list[_Savepoint] = []
        self.lines = lines
        self.columns = columns
        self.write_process_input = write_process_input
        self.bell_func = bell_func
        self.get_history_limit = get_history_limit
        self.osc_func = osc_func
        self.resize_func = resize_func
        self.may_resize = may_resize
        #: Told the whole `Surroundings` after any setter changed one of
        #: them: whoever mirrors this screen has to hear it, because none
        #: of it is in the bytes.
        self.surroundings_func = surroundings_func or (lambda surroundings: None)
        #: What XTVERSION answers, asked at each query: whoever owns the
        #: screen may name itself, and may name itself differently to
        #: different programs.
        self.version: Callable[[], str] = lambda: TERMINAL_VERSION
        #: Whoever serves kitty's clipboard (OSC 5522): told each finished
        #: write and each read, and answers the program. None answers
        #: EPERM, and DECRQM does not know the paste events mode.
        #: Lillecarl/pyterm#895.
        self.clipboard_func: Callable[[ClipboardRequest], None] | None = None
        #: Whoever names windows: told the name of each ``ESC k <name> ST``,
        #: screen's and tmux's way to name a window. None reads the
        #: sequence as xterm does, which has none: the name draws as text.
        #: Lillecarl/pyterm#1045.
        self.rename_func: Callable[[str], None] | None = None
        #: A write that is still arriving. A reset leaves it, as kitty does.
        self.kitty_clipboard = KittyClipboard()
        #: Whoever serves kitty's drag and drop (OSC 72): told each
        #: packet the program sends. None ignores them all, so a query
        #: goes unanswered and the program sees no support.
        #: Lillecarl/pyterm#894.
        self.dnd_func: Callable[[DndPacket], None] | None = None
        #: A chain of chunks still arriving, and what the program
        #: registered for. A reset leaves both, as kitty's window does.
        self.kitty_dnd = KittyDnd()
        #: Whoever serves kitty's file transfer (OSC 5113): told each
        #: command the program sends. None ignores them all, so a
        #: transfer waits for an answer that never comes.
        #: Lillecarl/pyterm#914.
        self.file_transfer_func: Callable[[TransferCommand], None] | None = None

        # The colours a pane starts with, before a program sets any. The
        # embedder replaces it when it learns the theme of the terminal
        # of the user, with `set_color_base`; a reset keeps it and takes
        # the colours that a program set away. Lillecarl/pyterm#285.
        self.color_base = color_base or COLOR_BASE

        # Stack of kitty keyboard protocol flags. ("CSI > flags u" pushes,
        # "CSI < number u" pops. See `report_kitty_keyboard`.)
        self.kitty_flags_stack: tuple[int, ...] = ()

        # What XTMODKEYS was told, per resource. Only resource 4,
        # modifyOtherKeys, changes what a key sends; the rest are kept
        # so that XTQMODKEYS answers what it was told.
        #
        # It belongs beside the flag stack and not with it. A program
        # asks for one or the other, and a terminal that had both would
        # have to say which wins; the flag stack does, because every
        # branch of the encoder answers before the extended one.
        self.key_modifier_options: dict[int, int] = {}

        # What XTFMTKEYS was told, per resource. The mirror of the
        # above: that one says how much modifier information a group
        # of keys carries, and this one says which form it goes out
        # in. Only resource 4 changes anything here.
        self.key_format_options: dict[int, int] = {}

        # What the terminal that feeds this pane its keys can report,
        # in the same flags. The host sets it; zero means a terminal
        # that speaks the legacy encoding only. It belongs to the host
        # and not to the screen, so a reset leaves it alone.
        self.keyboard_source_flags: int = 0

        # Whether to make up the halves of a key event that such a
        # terminal cannot send. With it, a pane gets what it asked for
        # from any keyboard; without it, a pane hears that it does not
        # have it. The host sets this one as well.
        self.synthesize_key_events: bool = True

        # Whether this pane may have anything but the legacy encoding.
        # The host sets it, and turning it off is the escape hatch for
        # a program that misbehaves under the newer ones.
        #
        # A pane that is not allowed hears so: it answers "CSI ? 0 u"
        # and "CSI > 4 ; 0 m" whatever it asked for, because a
        # capability that is claimed and not served is worse than one
        # that is missing. Lillecarl/pyterm#175.
        self.extended_keys_allowed: bool = True

        # The form a key leaves the legacy encoding in when the program
        # never said, with XTFMTKEYS: tmux's `extended-keys-format`.
        # The host sets it.
        self.other_keys_form: int = FormatOtherKeys.TILDE

        # The shapes of the pointer that "OSC 22" pushed. Each screen
        # keeps its own, the way kitty does.
        self.pointer_shapes = PointerShapes()

        # Kitty graphics protocol state: transmitted images and their
        # placements. (Reset and alternate screen switching replace the
        # whole state; see `reset` and `set_mode`.)
        self.graphics = GraphicsState()

        #: kitty's text sizing, OSC 66, and the DEC line attributes.
        #: Lillecarl/pyterm#892.
        self.text_sizes = TextSizes()

        #: The size of one cell, in pixels. A screen holds no pixels of
        #: its own, so this is what the thing that draws it says a cell
        #: is. It decides what "CSI 14/16/18 t" report, how "CSI 4 t"
        #: turns pixels into cells, and how many cells an image covers.
        #:
        #: `ASSUMED_CELL_WIDTH` by `ASSUMED_CELL_HEIGHT` until somebody
        #: says otherwise, because a screen with nobody drawing it has
        #: to answer those queries all the same.
        self.cell_width = ASSUMED_CELL_WIDTH
        self.cell_height = ASSUMED_CELL_HEIGHT

        #: How many frames a program has ended with "?2026l". Only ever
        #: grows, a reset included: a reader that holds a picture
        #: compares it to tell that a frame ended and the next one began
        #: within one feed.
        self.frames_drawn = 0

        self.reset()

    # ------------------------------------------------------------------
    # What a program turned on, as somebody outside asks it.
    #
    # A widget draws the screen and sends it keys. These say what the
    # program in it wants, so the widget does not read `self.mode`.

    @property
    def in_application_mode(self) -> bool:
        """
        True when we are in application mode. This means that the process is
        expecting some other key sequences as input. (Like for the arrows.)
        """
        # Not in cursor mode.
        return PrivateMode.APPLICATION_CURSOR_KEYS.flag in self.mode

    @property
    def mouse_support_enabled(self) -> bool:
        "True when mouse support has been enabled by the application."
        return PrivateMode.MOUSE_REPORTING.flag in self.mode

    @property
    def urxvt_mouse_support_enabled(self) -> bool:
        return PrivateMode.URXVT_MOUSE.flag in self.mode

    @property
    def sgr_mouse_support_enabled(self) -> bool:
        "Xterm Sgr mouse support."
        return PrivateMode.SGR_MOUSE.flag in self.mode

    @property
    def wheel_sends_arrows(self) -> bool:
        """
        Does a wheel that no mouse mode reports go to the program as
        arrows? Only on the alternate screen, with "?1007" set; that is
        the rule of xterm (`scrollbar.c`), Ghostty and Alacritty.
        """
        return self.in_alternate_screen and PrivateMode.ALTERNATE_SCROLL.flag in self.mode

    @property
    def bracketed_paste_enabled(self) -> bool:
        return PrivateMode.BRACKETED_PASTE.flag in self.mode

    @property
    def reports_focus(self) -> bool:
        return PrivateMode.FOCUS_EVENTS.flag in self.mode

    @property
    def draws_a_frame(self) -> bool:
        'Is the program between the two halves of "?2026"?'
        return PrivateMode.SYNCHRONIZED_OUTPUT.flag in self.mode

    @property
    def kitty_keyboard_flags(self) -> int:
        """
        The currently effective kitty keyboard protocol flags. (The top of
        the flag stack, or zero when the stack is empty.)
        """
        return current_flags(self.kitty_flags_stack)

    @property
    def deliverable_kitty_keyboard_flags(self) -> int:
        "The flags that this pane really gets, of the ones it asked for."
        if not self.extended_keys_allowed:
            return 0
        return deliverable_flags(
            self.kitty_keyboard_flags,
            self.keyboard_source_flags,
            self.synthesize_key_events,
        )

    @property
    def has_reverse_video(self) -> bool:
        "The whole screen is set to reverse video."
        return PrivateMode.REVERSE_VIDEO.flag in self.mode

    def encode_key(self, data: str, report=None, profile: KeyProfile = DEFAULT_KEY_PROFILE) -> str:
        """
        The bytes that one key press sends to the program on this
        screen.

        Three modes decide it, and the screen holds all three: the
        kitty keyboard protocol that the program turned on, xterm's
        modifyOtherKeys, and the application cursor keys of DECCKM.
        None of them belongs to whoever drew the keyboard, so a
        Textual widget and a prompt_toolkit widget send the same bytes
        for the same key.

        The kitty flags are the ones this pane really gets, and not the
        ones it asked for. One value answers the query of the pane and
        drives the encoding, so the answer holds.

        `profile` belongs to the person pressing the key and not to the
        screen: two clients in two terminals share one pane.
        """
        return translate_key_data(
            data,
            flags=self.deliverable_kitty_keyboard_flags,
            application_mode=self.in_application_mode,
            source_flags=self.keyboard_source_flags,
            synthesize=self.synthesize_key_events,
            modify_other_keys=self.modify_other_keys,
            application_keypad=self.in_application_keypad,
            format_other_keys=self.format_other_keys,
            backarrow_sends_backspace=self.backarrow_sends_backspace,
            report=report,
            profile=profile,
        )

    def encode_key_event(
        self, event: KeyEvent, exactly: bool = False, profile: KeyProfile = DEFAULT_KEY_PROFILE
    ) -> str:
        """
        The bytes one key event sends to the program on this screen.

        `encode_key` for a caller holding the key and not the bytes.

        **What this program cannot read, it is sent without**, which is
        what a keyboard delivers and is right for a key really pressed.
        `exactly` raises `keys.Unhearable` instead: nobody typing
        `send-keys super+a` means "type an a".
        """
        return translate_key_event(
            event,
            flags=self.deliverable_kitty_keyboard_flags,
            application_mode=self.in_application_mode,
            double=self.sends_a_release_of_its_own,
            modify_other_keys=self.modify_other_keys,
            application_keypad=self.in_application_keypad,
            format_other_keys=self.format_other_keys,
            backarrow_sends_backspace=self.backarrow_sends_backspace,
            exactly=exactly,
            profile=profile,
        )

    @property
    def sends_a_release_of_its_own(self) -> bool:
        """
        Whether a press to this pane carries its release behind it.

        `translate_key_data` works this out from `source_flags`. A key
        sent by name has no source, so it is named here for both.
        """
        return bool(
            self.synthesize_key_events
            and self.deliverable_kitty_keyboard_flags & KeyboardFlag.REPORT_EVENT_TYPES
            and not self.keyboard_source_flags & KeyboardFlag.REPORT_EVENT_TYPES
        )

    @property
    def backarrow_sends_backspace(self) -> bool:
        """
        DECBKM: the backarrow key sends a backspace, not a delete.

        Off is the right default and the pty agrees: `stty` on a fresh
        one reports "erase = ^?", which is the delete. A program that
        wants the other one asks for it.
        """
        return PrivateMode.BACKARROW_IS_BACKSPACE.flag in self.mode

    @property
    def in_application_keypad(self) -> bool:
        """
        The keypad sends SS3 forms rather than digits.

        A program turns it on so it can tell the keypad from the row
        of numbers above the letters. terminfo's `smkx` is usually
        "\\E[?1h\\E=", which asks for the application cursor keys and
        this in one string, so a screen that acts on one and not the
        other is in a state no real terminal is ever in.
        """
        return PrivateMode.APPLICATION_KEYPAD.flag in self.mode

    def set_application_keypad(self) -> None:
        'DECKPAM ("ESC ="): the keypad sends SS3 forms.'
        self.set_mode(PrivateMode.APPLICATION_KEYPAD, private=True)

    def reset_application_keypad(self) -> None:
        'DECKPNM ("ESC >"): the keypad sends digits again.'
        self.reset_mode(PrivateMode.APPLICATION_KEYPAD, private=True)

    @property
    def modify_other_keys(self) -> int:
        """
        How much of the keyboard leaves the legacy encoding.

        Nothing does, for a pane the host does not allow it. The
        answer to XTQMODKEYS goes with it, so a program that asks is
        told the truth rather than what it set.
        """
        if not self.extended_keys_allowed:
            return ModifyOtherKeys.OFF
        return self.key_modifier_options.get(KeyModifierResource.OTHER_KEYS, ModifyOtherKeys.OFF)

    @property
    def format_other_keys(self) -> int:
        """
        Which of its two forms the extended mode writes a key in.

        Zero for a pane the host holds back, the same as the mode it
        chooses the form of: a form nothing writes is not a form.
        """
        if not self.extended_keys_allowed:
            return FormatOtherKeys.TILDE
        return self.key_format_options.get(KeyModifierResource.OTHER_KEYS, self.other_keys_form)

    def set_key_format_options(self, *params: int) -> None:
        """
        XTFMTKEYS ("CSI > Pp ; Pv f"): which form a key with a modifier
        goes out in.

        The mirror of XTMODKEYS, and the same shape: a resource alone
        puts that one back, and a value sets it. The two together are
        one feature -- how much leaves the legacy encoding, and how
        what leaves is written. Lillecarl/pyterm#185.
        """
        self._remember_a_key_option(self.key_format_options, params)

    def report_key_format_options(self, *params: int) -> None:
        'XTQFMTKEYS ("CSI ? Pp g"): what is one of them set to?'
        if not params:
            return
        resource = _first_parameter(params[0])
        if resource == KeyModifierResource.OTHER_KEYS:
            value = self.format_other_keys
        else:
            value = self.key_format_options.get(resource, 0)
        self.reply(KeyOptionReport(Csi.XTFMTKEYS, resource, value))

    @staticmethod
    def _remember_a_key_option(options: dict[int, int], params: Sequence[object]) -> None:
        """
        What XTMODKEYS and XTFMTKEYS both do with what they carry.

        With no parameter at all every resource goes back to where it
        started, and with the resource alone that one does. xterm says
        both, and the two are told apart because a sequence that writes
        no parameter carries none, while "CSI > 0 f" carries a zero.
        Lillecarl/pyterm#180.
        """
        if not params:
            options.clear()
            return
        resource = _first_parameter(params[0])
        if len(params) < 2:
            options.pop(resource, None)
            return
        options[resource] = _first_parameter(params[1])

    def set_key_modifier_options(self, *params: int) -> None:
        """
        XTMODKEYS ("CSI > Pp ; Pv m"): how much modifier information a
        group of keys carries.

        A program that is finishing sends "CSI > 4 m" to put
        modifyOtherKeys back. `_remember_a_key_option` says what the
        rest of the shape is.

        A value this screen does not act on is still kept, so that
        XTQMODKEYS answers what it was told. A resource that is
        remembered and not acted on is honest; one that is forgotten
        makes a program believe it failed to set it.
        """
        self._remember_a_key_option(self.key_modifier_options, params)

    def report_key_modifier_options(self, *params: int) -> None:
        """
        XTQMODKEYS ("CSI ? Pp m"): what is one of them set to?

        The answer is an XTMODKEYS control, so a program can send it
        back to restore the state. That is xterm's reason for the
        shape, and it is why the answer names the resource as well as
        the value.

        A resource nobody has set answers zero. xterm starts some of
        them at other numbers, because it really does encode a cursor
        key or a function key that way. This screen does not, so zero
        is what it does, and a capability that is claimed and not
        served is worse than one that is missing.
        """
        if not params:
            return
        resource = _first_parameter(params[0])
        if resource == KeyModifierResource.OTHER_KEYS:
            # The one this screen acts on, so the answer is what it
            # really does and not what it was told.
            value = self.modify_other_keys
        else:
            value = self.key_modifier_options.get(resource, 0)
        self.reply(KeyOptionReport(Csi.XTMODKEYS, resource, value))

    def wrap_paste(self, text: str) -> str:
        """
        Text that a person pasted, as the program on this screen wants
        it.

        A program that turned bracketed paste on is told where the
        paste starts and ends, so it can tell pasted text from typing.
        A program that did not gets the text as it stands.
        """
        if self.bracketed_paste_enabled:
            return "\x1b[200~" + text + "\x1b[201~"
        return text

    # ------------------------------------------------------------------
    # Answering a program.
    #
    # Every reply goes out through one of these, so the choice between
    # seven and eight bit controls is made in one place.

    def _control(self, final: str) -> str:
        """
        A C1 control, spelled the way the program asked for.

        Every C1 control has two spellings. Seven bits is `ESC` and a
        letter, and eight bits is the single byte 0x40 above that
        letter: `CSI` is `ESC [` or 0x9b. S8C1T ("ESC SP G") picks the
        second and S7C1T ("ESC SP F") picks the first.

        The mode exists so that a program can parse an answer without
        the escape. It has to reach every control the terminal writes,
        or the program still finds two bytes where it looks for one.
        xterm switches all of them in `unparseputc1`, and so does
        libvterm in `vterm_push_output_sprintf_ctrl`.

        A C1 byte is a byte and not a character, so UTF-8 has no
        spelling for it. It travels as a surrogate, which is Python's
        channel for exactly that, and the backend encodes it back with
        "surrogateescape".
        """
        if self.seven_bit_controls:
            return "\x1b" + final
        return chr(0xDC00 + 0x40 + ord(final))

    def encode_report(self, answer: CsiReport | StringReport) -> str:
        """
        A report as this screen writes it, with the controls that S8C1T
        picked.

        A string sequence ends with ST, whatever `end` it carries: the
        program asked in the form this screen answers in.
        """
        if isinstance(answer, CsiReport):
            return self._control("[") + answer.body()
        sequence = answer.sequence()
        return self._control(sequence.kind) + sequence.payload + self._control("\\")

    def reply(self, answer: CsiReport | StringReport) -> None:
        """
        Answer the program. A report the person makes, such as a mouse
        click, is input: the embedder writes `encode_report` to the
        program itself, because a mirrored screen drops its replies and
        must not drop a click. Lillecarl/pyterm#761.
        """
        self.write_process_input(self.encode_report(answer))

    def set_seven_bit_controls(self) -> None:
        'S7C1T ("ESC SP F"): answer with "ESC" and a letter.'
        self.seven_bit_controls = True

    def set_eight_bit_controls(self) -> None:
        'S8C1T ("ESC SP G"): answer with one C1 byte.'
        self.seven_bit_controls = False

    # ------------------------------------------------------------------
    # Starting over.
    #
    # RIS takes everything, DECSTR takes the settings and leaves the
    # text, and `_reset_screen` takes the cells alone.

    def reset(self) -> None:
        """Resets the terminal to its initial state.

        * Scroll margins are reset to screen boundaries.
        * Cursor is moved to home location -- ``(0, 0)`` and its
          attributes are set to defaults.
        * Screen is cleared -- every cell goes, so every column reads
          back as `pyte.cells.UNWRITTEN`.
        * Tabstops are reset to "every eight columns".

        .. note::

           Neither VT220 nor VT102 manuals mentioned that terminal modes
           and tabstops should be reset as well, thanks to
           :manpage:`xterm` -- we now know that.
        """
        # Is the terminal on the 132 column page, and was it allowed
        # onto it? Read both before the modes go. Reading them after is
        # the fault that `RISTests.test_RIS_ResetDECCOLM` of esctest2
        # names: an older xterm dropped DECCOLM first and then found
        # nothing to undo, so the page stayed wide.
        # `__init__` builds the state by calling this, so there are no
        # modes yet the first time round. A terminal that does not
        # exist yet is on no page.
        modes = getattr(self, "mode", frozenset())
        on_the_wide_page = PrivateMode.ALLOW_80_TO_132.flag in modes and PrivateMode.COLUMNS_132.flag in modes

        self._reset_screen()

        # What "ESC 7" saved goes with everything else. RIS is the
        # power-up state, and a terminal that has just been turned on
        # remembers no cursor.
        #
        # DECSTR already emptied this, and RIS did not, which is the
        # wrong way round: the soft reset is the weaker of the two.
        # Alacritty, Ghostty, kitty and xterm.js all forget the save on
        # RIS; libvterm and WezTerm keep it, and they keep it on DECSTR
        # as well, so neither of them is drawing the line where ptterm
        # drew it.
        #
        # A list of its own, because a save writes into the list that is
        # there rather than making a new one.
        self.savepoints: list[_Savepoint] = []

        # The window title, the icon label, the stack that "CSI 22 t"
        # pushes them onto and the modes that say how they are written.
        # A reset gives a fresh one, the way it takes away everything
        # else that a program set.
        self.titles = Titles()
        # "OSC 7501": records belong to the terminal, and RIS takes them.
        # The embedder hears of it, as of any change to them.
        if getattr(self, "program_status", None) is None:
            self.program_status = ProgramStatuses()
        elif self.program_status.records:
            self.program_status.clear()
            self._forward_osc(Osc.PROGRAM_STATUS, "")
        # "OSC 6": the colour the embedder draws this pane's tab in, as
        # red, green and blue. Lillecarl/pyterm#788.
        self.tab_color: tuple[int, int, int] | None = None

        # Reset the kitty keyboard protocol flag stack as well. (RIS is a
        # full terminal reset. It also clears all graphics.)
        self.kitty_flags_stack = ()
        self.graphics.clear()
        self.text_sizes.clear()

        # XTMODKEYS goes back to where it started too, and so does
        # XTFMTKEYS. Neither swaps with the alternate screen, the way
        # the flag stack does: xterm holds them as resources of the
        # terminal and not as state of a screen, so a program that
        # switches screens keeps what it set.
        self.key_modifier_options = {}
        self.key_format_options = {}

        # The shape of the cursor, as DECSCUSR names it. A reset puts
        # it back to the shape that the terminal starts with.
        self.cursor_style = DEFAULT_CURSOR_STYLE

        # Has a program in here ever said what the cursor should look
        # like? Until one does, the shape above is a guess and not an
        # ask, and whoever draws this pane has to leave the cursor of
        # the person alone. A pane that names a shape nobody asked for
        # takes away the one they chose.
        self.cursor_style_asked = False

        # kitty's extra cursors and their colours. The object stays, so
        # that its count of changes goes on rising for whoever draws it.
        extra_cursors = getattr(self, "extra_cursors", None)
        if extra_cursors is None:
            self.extra_cursors = ExtraCursors()
        else:
            extra_cursors.reset()

        # The marks that SPA and DECSCA put on the cells that a
        # program draws next. Nothing is marked to start with.
        self.protection = Protection.NONE

        # The character that REP repeats. Nothing is drawn yet, so a
        # repeat now draws nothing.
        self.last_character = ""

        # The private modes that XTSAVE put away, by the number that
        # the sequence carries. XTRESTORE reads them. A mode that was
        # never saved is not here, and a restore of it changes
        # nothing.
        self.saved_modes: dict[int, bool] = {}
        # The ANSI modes of `SAVED_WITHOUT_NUMBERS`, by number. They
        # have no place above, where 4 is a private mode.
        self.saved_ansi_modes: dict[int, bool] = {}

        # The colours that a program set with "OSC 4", "OSC 5" and
        # "OSC 10". A pane starts with nothing set and answers a query
        # from the base that the embedder set. A reset gives a fresh
        # one on the same base, so every colour a program asked for
        # goes away together, and what the embedder said stays.
        self.colors = ColorOverrides(self.color_base)

        # Does the cursor wait to wrap? A character in the last column
        # of the line leaves the cursor one column further, and the
        # next character starts the line below.
        #
        # The place alone does not say so. With a right margin the wait
        # sits one column after the margin, and a program can put the
        # cursor there itself. The two look the same and behave
        # differently, so the wait is a flag and not a place.
        self.pending_wrap = False

        # The settings that a program writes and reads back with
        # DECRQSS. ptterm keeps each one and acts on none of them; the
        # docstring of each handler says what it would do.
        self.attribute_extent = AttributeExtent.STREAM
        self.active_display = StatusDisplay.MAIN
        self.status_line = StatusLineType.NONE
        self.conformance_level = DEFAULT_CONFORMANCE_LEVEL
        self.seven_bit_controls = True
        self.lines_per_screen = self.lines

        # Reset modes.
        self.mode = {
            # Autowrap mode. (default: disabled).
            PrivateMode.AUTOWRAP.flag,
            # Text cursor enable mode. (default enabled).
            PrivateMode.SHOW_CURSOR.flag,
            # On in Ghostty and Alacritty, and kitty and WezTerm send
            # the arrows with no mode at all; off in xterm alone. codex
            # sets it anyway; `less` does not ask, and scrolls on arrows.
            PrivateMode.ALTERNATE_SCROLL.flag,
            # On in kitty, which has no mode to turn it off, in Ghostty
            # by default, and in tmux. Lillecarl/pyterm#800.
            PrivateMode.GRAPHEME_CLUSTERS.flag,
        }

        # According to VT220 manual and ``linux/drivers/tty/vt.c``
        # the default G0 charset is latin-1, but for reasons unknown
        # latin-1 breaks ascii-graphics; so G0 defaults to cp437.

        # XXX: The comment above comes from the original Pyte implementation,
        #      it seems for us that LAT1_MAP should indeed be the default, if
        #      not a French version of Vim would incorrectly show some
        #      characters.
        # Has a double width character ever reached the screen? Nearly
        # no pane draws one, and the repair that a broken pair needs
        # costs a lookup for every character. The flag skips it.
        self._wide_chars = False

        # Has a cell that an erase has to leave alone ever reached the
        # screen? Nearly no program marks one, and the flag keeps the
        # erasing of a whole screen from looking at every cell.
        self._protected_chars = False

        # The four slots a program designates a character set into, and
        # which of them the letters come from.
        #
        # **Every one of them starts on ASCII.** pyte started G1 on the
        # line drawing set, and a stray shift out then turned every
        # letter into a box character.
        self.gl = 0
        self.g_charsets = [cs.LAT1_MAP] * 4

        #: The slot a single shift named, for the next character only.
        #: `draw` takes one character from it and puts this back.
        #: Lillecarl/pyterm#375.
        self.single_shift: int | None = None

        # From ``man terminfo`` -- "... hardware tabs are initially
        # set every `n` spaces when the terminal is powered up. Since
        # we aim to support VT102 / VT220 and linux -- we use n = 8.

        # (We choose to create tab stops until x=1000, because we keep the
        # tab stops when the screen increases in size. The OS X 'ls' command
        # relies on the stops to be there.)
        self.tabstops = set(range(8, 1000, 8))

        # The first page, while the alternate screen is in front.
        self._original_screen: Page | None = None
        # The alternate screen, while the first one is in front. A
        # terminal keeps one alternate screen for its whole life and
        # hands it back with what it held, so this outlives a visit.
        # `None` means that nothing was ever drawn on it.
        self._alternate_screen: Page | None = None
        self._alternate_screen_vars: dict = {}
        # The first page's state, while the alternate screen is in front.
        self._original_screen_vars: dict = {}

        # A reset gives the 80 column page back. The ask goes out last,
        # because the modes above decide whether it goes out at all,
        # and the embedder answers it by resizing this screen.
        #
        # The page is clear already, so this does not clear it again
        # the way DECCOLM does.
        if on_the_wide_page:
            self.resize_func(None, self.NARROW_PAGE)

    def soft_reset(self, *params: int, **kwargs) -> None:
        """
        DECSTR ("CSI ! p"): put the settings back, and keep the screen.

        A soft reset leaves the text and the cursor where they are. It
        takes away what a program changed about the terminal, so that
        the next program starts from one that it knows. A program that
        ends sends this, and a program that starts sends it as well.

        The scrolling region goes back to the whole screen, in the rows
        and in the columns, and the cursor that a save remembers goes
        home. Autowrap stays on: the DEC manuals turn it off, and xterm
        keeps it on because programs came to count on it.

        The alternate screen is not a setting of this kind. A soft
        reset on it leaves it in front, the way xterm does.
        """
        self.margins = None
        self.horizontal_margins = None

        # xterm's DECSTR leaves the wheel alone too: alternate scroll is
        # a setting of the person's, not of the program's. So is how
        # wide a cluster is, which the cells already on the screen took.
        kept = self.mode.intersection(
            [*self._ALTERNATE_SCREEN_MODES, PrivateMode.ALTERNATE_SCROLL.flag, PrivateMode.GRAPHEME_CLUSTERS.flag]
        )
        self.mode = {PrivateMode.AUTOWRAP.flag, PrivateMode.SHOW_CURSOR.flag}
        self.mode.update(kept)
        self.page.show_cursor = True

        # A list of its own, because a save writes into the list that
        # is there rather than making a new one.
        self.savepoints = []

        self.extra_cursors.reset()

        self.gl = 0
        self.g_charsets = [cs.LAT1_MAP] * 4
        self.single_shift = None

        # A soft reset takes the mark off what a program draws next.
        # The cells that carry one already keep it.
        self.protection = Protection.NONE

        self._reset_rendition()

    # ------------------------------------------------------------------
    # Protection: which cells an erase leaves alone.
    #
    # Two commands mark a cell and each one holds a different erase
    # away from it. `cells.Protection` carries both marks.

    def start_protected_area(self) -> None:
        """
        SPA ("ESC V"): mark the cells that a program draws next.

        ED, EL and ECH leave a marked cell alone. The mark comes from
        ISO 6429, and it is not the mark that DECSCA sets: the
        selective erases read both, and these three read only this
        one.
        """
        self.protection |= Protection.ISO

    def end_protected_area(self) -> None:
        'EPA ("ESC W"): stop marking the cells that a program draws.'
        self.protection &= ~Protection.ISO

    def set_character_protection(self, *params: int, **kwargs) -> None:
        """
        DECSCA ("CSI Ps " q"): mark the cells that a program draws next.

        One marks them, and zero and two take the mark away. DECSED and
        DECSEL leave a marked cell alone, and ED, EL and ECH do not:
        that is the whole difference between the two pairs.
        """
        if (_param(params, 0)) == 1:
            self.protection |= Protection.DEC
        else:
            self.protection &= ~Protection.DEC

    def _erase_holds(self, cell: Cell, selective: bool) -> bool:
        """
        True when an erase has to leave this cell alone.

        A selective erase reads both marks. xterm reads the mark of
        ISO 6429 there as well, for the programs that came before
        DECSCA, and this follows xterm.
        """
        if not self._protected_chars:
            return False

        marks = protection_of(cell)
        if not marks:
            return False
        return True if selective else bool(marks & Protection.ISO)

    def _reset_rendition(self) -> None:
        """
        Draw what comes next plainly, and under no hyperlink.

        A screen carries neither: its cells hold the rendition and the
        link that they were drawn with. Taking a screen therefore
        starts plain, whether the screen is a new one or the one that
        the last visit left.
        """
        self._rendition = PLAIN
        # The target of the hyperlink that is open ("OSC 8"), and the
        # id that joins its pieces. These two are what a program last
        # sent, and a program may send an id with no target. **A cell
        # carries `appearance.hyperlink_id`, which is empty whenever
        # there is no link.** Read that one to draw.
        self.hyperlink = ""
        self.hyperlink_id = ""
        # The two together, which is what a cell carries. They change
        # apart from each other, so this is rebuilt from both.
        self._appearance = PLAIN_APPEARANCE

    # -- which rows have changed ------------------------------------------
    #
    # A front end draws every visible row of every frame, because
    # nothing says which rows moved. These three say it.
    #
    # **The state that decides a redraw lives on the reader.** A set of
    # dirty rows here would need somebody to empty it, and there is no
    # such person: two widgets draw one screen, and pymux gives several
    # clients one pane. A screen that knew its readers would have to
    # register them, and a pure layer that tracks its consumers is not
    # pure. A count that only goes up needs no emptying. Each reader
    # keeps the count it last drew, per row, and a reader that attaches
    # late remembers nothing, so every row looks new and it draws the
    # whole screen once. Lillecarl/pyterm#128.

    # ------------------------------------------------------------------
    # What a reader has to draw again.
    #
    # The screen counts writes per row and every reader keeps its own
    # mark, because two widgets and several clients read one screen.
    # Lillecarl/pyterm#130.

    def touch(self, row: int) -> None:
        "Say that one row of `data_buffer` has changed."
        self.writes += 1
        self.written_at[row] = self.writes

    def touch_rows(self, rows: Iterable[int]) -> None:
        "Say that each of these rows has changed."
        writes = self.writes
        written_at = self.written_at
        for row in rows:
            writes += 1
            written_at[row] = writes
        self.writes = writes

    def touch_everything(self) -> None:
        """
        Say that every row a reader could hold has changed.

        A reset, a switch to the other page and a reflow all replace the
        buffer rather than write into it. The rows a reader remembers
        are gone, and the rows that take their numbers are new, so both
        sets have to say so. A row that no longer exists says so as
        well: without that, a reader keeps drawing one that went.

        **It says it once, and not once per row.** Every row takes its
        count from `everything_at` while it has none of its own, so
        emptying `written_at` moves all of them at the same time. A row
        written afterwards takes a larger count and moves again.

        Writing on each row instead cost the whole buffer. Opening a
        full screen program and closing it again touches every row four
        times, which at fifty thousand rows of history was a million
        and a half bytecode instructions for two escape sequences.
        Lillecarl/pyterm#10.
        """
        self.writes += 1
        self.everything_at = self.writes
        self.written_at.clear()
        # Rotations refer to rows this replaces, so they go with it.
        # The sequence keeps counting: a reader whose mark predates
        # the new oldest entry rebuilds everything instead, which also
        # drops entries from before the reset that every guard would
        # otherwise let through.
        self.scroll_seq += 1
        del self.scrolls[:]

    def _reset_screen(self) -> None:
        """Reset the Screen content. (also called when switching from/to
        alternate buffer."""
        # Before the page goes, so that the rows it held are counted.
        # The first call of all builds the page, and there is nothing to
        # count then.
        if hasattr(self, "page"):
            self.touch_everything()
        self.page = Page()

        self.data_buffer = self.page.data_buffer
        self.pt_cursor_position = CursorPosition(0, 0)

        self._reset_rendition()

        self.margins = None
        self.horizontal_margins: HorizontalMargins | None = None

        # One of its own, because the stack is changed in place and the
        # screen this one replaces still holds the old object.
        self.pointer_shapes = PointerShapes()

        self.max_y = 0  # Max 'y' position to which is written.

        #: The lowest row number the buffer can hold. Everything under
        #: it left the history and is gone for good.
        #:
        #: It is here so that a prune costs the rows it drops and not
        #: the rows it keeps. A pane at fifty thousand rows prunes a
        #: hundred of them at a time, and reading the whole buffer to
        #: find those hundred made printing a line three times as
        #: expensive as it is at two thousand. Lillecarl/pyterm#10.
        self.history_floor = 0

        #: The lowest row that is laid out at the width the screen has
        #: now. A reflow lays out the screen and the lines that reach
        #: it, and leaves the history alone, so a row under this one
        #: keeps the width it was written at. Lillecarl/pyterm#137.
        self.reflow_floor = 0

    #: The two page widths that DECCOLM names.
    NARROW_PAGE = 80
    WIDE_PAGE = 132

    #: The private modes that a later DEC terminal brought, and the
    #: level that brought each one. DECSCL can ask for an earlier
    #: terminal, and then the mode is not there to set.
    _MODE_LEVELS = {
        PrivateMode.LEFT_RIGHT_MARGIN: ConformanceLevel.VT400,
        PrivateMode.NO_CLEAR_ON_COLUMN_CHANGE: ConformanceLevel.VT500,
    }

    # ------------------------------------------------------------------
    # Which modes this terminal has at all.
    #
    # DECSCL can ask for an earlier terminal, and a mode a later one
    # brought is then not there to set. The embedder gates a few more.

    def _level_carries(self, number: int) -> bool:
        """
        Does the terminal that DECSCL named carry this private mode?

        A mode that no DEC terminal ever had is carried at every level:
        the levels say what a DEC terminal is, and xterm adds its own
        modes on top of all of them.
        """
        needed = self._MODE_LEVELS.get(number)
        return needed is None or self.conformance_level >= needed

    #: The private modes that exist only where the embedder will give a
    #: pane room. They are not features of the emulator: they are ways
    #: for a program to ask for a different page, and a pane that cannot
    #: have one has no honest answer but "I do not know that mode".
    #:
    #: xterm keeps DECNCSM behind its `allowWindowOps` resource, and
    #: esctest2 marks `DECRQMTests.test_DECRQM_DEC_DECNCSM`
    #: `optionRequired` on it. A pane's version of that resource is
    #: `allow-program-resize`.
    #:
    #: **DECCOLM and its mode 40 are not in here, and the suite is why.**
    #: `DECSCLTests.test_DECSCL_Level4_SupportsDECSLRMDoesntSupportDECNCSM`
    #: carries no such marker, so xterm takes mode 40 whatever the
    #: resource says, and DECCOLM still clears the page. Refusing the
    #: mode would stop the clear as well, and that test would fail.
    _MODES_THE_EMBEDDER_GATES = frozenset([PrivateMode.NO_CLEAR_ON_COLUMN_CHANGE])

    def _embedder_carries(self, number: int) -> bool:
        """
        Will the embedder let this screen carry this private mode?

        Read every time and never cached: a person can turn
        `allow-program-resize` on and off while a pane runs, and a
        program that asks twice deserves the answer that holds now.

        Only the modes in `_MODES_THE_EMBEDDER_GATES` can be refused,
        and kitty's paste events, which need an embedder that serves a
        clipboard. Everything else the embedder has no opinion about.
        """
        if number == PrivateMode.PASTE_EVENTS:
            return self.clipboard_func is not None
        if number not in self._MODES_THE_EMBEDDER_GATES:
            return True
        return self.may_resize()

    def _carries(self, number: int) -> bool:
        """
        Does this screen carry this private mode at all, right now?

        Two things can take a mode away. DECSCL names a terminal that
        never had it, and the embedder refuses the room that the mode is
        about.
        """
        return self._level_carries(number) and self._embedder_carries(number)

    def _may_change_the_page_width(self) -> bool:
        """
        May DECCOLM take the page between 80 and 132 columns?

        Only while private mode 40 is set. xterm keeps the width behind
        that mode because DECCOLM clears the screen, and a program that
        sets it by accident would throw the screen away.
        """
        return PrivateMode.ALLOW_80_TO_132.flag in self.mode

    def _ask_for_page_width(self, columns: int) -> None:
        """
        DECCOLM: ask for a page of `columns` columns, and clear it.

        The width goes through `resize_func`, the way every other ask
        for room does. A pane is not a window: it sits in a layout, and
        the embedder decides whether it may grow and how far. So the
        pane may end up no wider than it was.

        The screen is cleared and the cursor goes home. That is what a
        DEC terminal does, and a program that sends DECCOLM expects to
        start from an empty page. DECNCSM ("?95") is how a program says
        it wants to keep what is there.
        """
        self.resize_func(None, columns)
        if self._keeps_the_page_through_a_width_change():
            return
        self.erase_in_display(2)
        self.cursor_position()

    def _keeps_the_page_through_a_width_change(self) -> bool:
        """
        Does DECNCSM hold the page through a DECCOLM?

        The VT510 brought the mode, so a program that asked for an
        earlier terminal with DECSCL does not get it. esctest2 asks for
        both readings, at level 4 and at level 5.
        """
        if self.conformance_level < ConformanceLevel.VT500:
            return False
        return PrivateMode.NO_CLEAR_ON_COLUMN_CHANGE.flag in self.mode

    # ------------------------------------------------------------------
    # The size of the screen.
    #
    # A resize lays the buffer out again at the new width; `_reflow` at
    # the end of this file does that work.

    def set_cell_size(self, width: int, height: int) -> None:
        """
        Say how big one cell is, in pixels, on the thing that draws
        this screen.

        **The placements that were worked out are worked out again.** A
        placement that named no "c" and no "r" covers
        `ceil(pixels / cell)` cells, and that count is only as good as
        the cell it was counted against. A placement the program sized
        itself is left alone: it asked for cells, and cells are what it
        still gets. Lillecarl/pyterm#371.

        tmux throws every image away instead (`image_free_all`, on any
        resize). **Counting again rather than dropping is what makes
        the first report safe**: a pane starts at the assumed cell, its
        client answers "CSI 16 t" a moment later, and a program that
        drew in between would lose its picture for good.
        """
        if width <= 0 or height <= 0:
            return
        if (width, height) == (self.cell_width, self.cell_height):
            return
        self.cell_width = width
        self.cell_height = height
        self.graphics.count_the_cells_again(self)
        self.surroundings_func(self.surroundings)

    def set_keyboard_source(
        self, flags: int, synthesize: bool, extended_allowed: bool, other_keys_form: int = FormatOtherKeys.TILDE
    ) -> None:
        """
        Say what the keyboard in front of this screen can report, in
        kitty's flags, whether to make up the halves of an event it
        cannot send, whether anything but the legacy encoding is
        allowed, and the form of a key that leaves it when the program
        never said. The four fields `__init__` describes.
        """
        if (flags, synthesize, extended_allowed, other_keys_form) == (
            self.keyboard_source_flags,
            self.synthesize_key_events,
            self.extended_keys_allowed,
            self.other_keys_form,
        ):
            return
        self.keyboard_source_flags = flags
        self.synthesize_key_events = synthesize
        self.extended_keys_allowed = extended_allowed
        self.other_keys_form = other_keys_form
        self.surroundings_func(self.surroundings)

    @property
    def surroundings(self) -> Surroundings:
        "Everything the embedder told this screen, as one value."
        return Surroundings(
            self.cell_width,
            self.cell_height,
            self.color_base,
            self.keyboard_source_flags,
            self.synthesize_key_events,
            self.extended_keys_allowed,
            self.other_keys_form,
        )

    def surround(self, surroundings: Surroundings) -> None:
        "Take everything an embedder says at once: a mirror takes its source's."
        self.set_cell_size(surroundings.cell_width, surroundings.cell_height)
        self.set_color_base(surroundings.color_base)
        self.set_keyboard_source(
            surroundings.keyboard_source_flags,
            surroundings.synthesize_key_events,
            surroundings.extended_keys_allowed,
            surroundings.other_keys_form,
        )

    def resize(self, lines: int | None = None, columns: int | None = None) -> None:
        # Save the dimensions.
        lines = lines if lines is not None else self.lines
        columns = columns if columns is not None else self.columns

        if self.lines != lines or self.columns != columns:
            # The last row of the screen the buffer was written into.
            # It is read here, before the height changes, because the
            # reflow looks for the top of the buffer there. A shorter
            # screen moves that row down past rows the buffer holds.
            bottom = self.line_offset + self.lines - 1

            # The same row for the page nobody is looking at, worked out
            # before the height changes for the same reason. It cannot
            # be read off `line_offset`, which answers for the page that
            # is showing. Lillecarl/pyterm#205.
            stashed, stashed_vars = self._the_page_that_is_not_showing()
            stashed_bottom = None if stashed is None else self._bottom_for(stashed_vars["max_y"])

            self.lines = lines
            self.columns = columns
            self.extra_cursors.crop(lines, columns)

            # A reflow moves rows and cuts lines, and a block is cells on
            # rows. kitty loses a block that no longer fits; this loses
            # every one, and its cells keep the text.
            self.text_sizes.clear()
            if stashed_vars is not None and "text_sizes" in stashed_vars:
                stashed_vars["text_sizes"].clear()

            self._reset_offset_and_margins()

            # A height that was reduced used to hold `max_y` down to
            # the cursor here, so that clearing the screen and then
            # making it shorter did not keep the cursor at the top with
            # content hidden under it.
            #
            # **`_reflow` answers that now**, the way libvterm does:
            # the content says how far the buffer reaches, the screen
            # is the last rows of it, and the cursor is held inside the
            # screen rather than the screen held to the cursor.
            # Lillecarl/pyterm#148.
            #
            # The alternate screen is cut down instead. A full-screen
            # program owns that screen and redraws it, and five of the
            # seven judges of the panel do the same. `_clip` says the
            # rest. Lillecarl/pyterm#194.
            if self.in_alternate_screen:
                self._clip()
            else:
                self._reflow(bottom)

            # And the one nobody is looking at, which used to come back
            # at the width it was stashed at. Lillecarl/pyterm#205.
            if stashed is not None:
                self._lay_out_the_stashed_page(stashed, stashed_vars, stashed_bottom)

            # A program that asked for it learns the new size in band.
            self.notify_of_resize()

    def _bottom_for(self, max_y: int) -> int:
        """
        The last row of the screen, for a page whose content ends there.

        The same arithmetic as `line_offset`, for a page whose fields
        are not the ones on `self`.
        """
        return max(0, max_y - self.lines + 1) + self.lines - 1

    def _the_page_that_is_not_showing(self):
        """
        The stashed page and the state that was stashed with it.

        One of the two is always stashed once a program has taken the
        alternate screen: the first screen while it runs, and the
        alternate one after it stops, because "?47" and "?1047" find
        what the last visit left. `(None, None)` before that, when the
        alternate screen has never been used.
        """
        if self._original_screen is not None:
            return self._original_screen, self._original_screen_vars
        if self._alternate_screen is not None:
            return self._alternate_screen, self._alternate_screen_vars
        return None, None

    def _lay_out_the_stashed_page(self, page, variables: dict, bottom: int) -> None:
        """
        Lay the stashed page out at the size the screen has now.

        A resize laid out `self.page` alone, so the other page came
        back at the width it was stashed at: a row of 31 cells on a
        screen 20 columns wide, which every reader of it disagrees
        about. It is the ordinary case and not a corner -- a person
        resizes the window while `vim` is up, and quits it.
        Lillecarl/pyterm#205.

        **The stashed page is laid out the way it would be if it were
        showing.** The first screen reflows and the alternate one is cut
        down, which is the same rule as in `resize` and for the same
        reasons. Lillecarl/pyterm#194.

        libvterm and kitty both do this. `resize()` in libvterm's
        `src/screen.c` calls `resize_buffer` for buffer 0 and then for
        buffer 1 on every resize, whichever of them is active, and
        kitty's `rewrap()` hands `main_linebuf` and `alt_linebuf` to
        their own resizers in the same breath.

        Everything a layout reads is in `swap_variables`, so standing on
        the other page is those and `page` itself. What the layout
        leaves is written back into the stash, because that page has to
        come back the way this left it and not the way it arrived.
        """
        held_page = self.page
        held = {name: getattr(self, name) for name in self.swap_variables}

        self.page = page
        for name, value in variables.items():
            setattr(self, name, value)

        try:
            # The stashed page is the alternate one exactly when this
            # screen is not on it.
            if self.in_alternate_screen:
                self._reflow(bottom)
            else:
                self._clip()
        finally:
            variables.update({name: getattr(self, name) for name in self.swap_variables})
            self.page = held_page
            for name, value in held.items():
                setattr(self, name, value)

    def notify_of_resize(self) -> None:
        """
        Tell the program in this pane how big the pane is, in band.

        A program that sets private mode 2048 reads the size from its
        own input instead of from SIGWINCH. That is what a program
        behind a multiplexer or an ssh connection needs: the signal
        does not travel, the escape sequence does.

        The pixel size follows the cell that `pyte.images` assumes,
        so it agrees with what "CSI 14 t" and "CSI 16 t" report.
        """
        if PrivateMode.INBAND_RESIZE.flag not in self.mode:
            return

        self.reply(
            InBandSizeReport(
                self.lines,
                self.columns,
                self.lines * self.cell_height,
                self.columns * self.cell_width,
            )
        )

    # ------------------------------------------------------------------
    # The rows of the buffer.
    #
    # The buffer holds the history above the screen, so a row number is
    # not a row of the screen. `line_offset` is the first row shown.
    # A note about a row lives on the `Row`. Lillecarl/pyterm#136.

    @property
    def line_offset(self) -> int:
        "Return the index of the first visible line."
        cpos_y = self.pt_cursor_position.y

        # NOTE: the +1 is required because `max_y` starts counting at 0 for the
        #       first line, while `self.lines` is the number of lines, starting
        #       at 1 for one line. The offset refers to the index of the first
        #       visible line.
        #       For instance, if we have: max_y=14 and lines=15. Then all lines
        #       from 0..14 have been used. This means 15 lines are used, and
        #       the first index should be 0.
        return max(0, self.max_y - self.lines + 1)

    def is_wrapped(self, row: int) -> bool:
        """
        Whether a wrap brought this row into being, so that it holds
        the rest of the row above it.

        **It does not make the row.** The buffer answers a missing row
        with a new one, and a question must not write: a row under
        `history_floor` would come back from the dead, and a row above
        the screen would move the top of the buffer.
        """
        line = self.page.data_buffer.get(row)
        return line is not None and line.wrapped

    def set_wrapped(self, row: int, wrapped: bool = True) -> None:
        """
        Say that a wrap did or did not bring this row into being.

        Saying that one did makes the row, because the text that
        wrapped onto it is about to be written there. Saying that one
        did not leaves a row that is not there alone.
        """
        if wrapped:
            self.page.data_buffer[row].wrapped = True
            return
        self._forget_the_wrap_marks([row])

    def mark_row(self, mark: page_module.RowMark) -> None:
        """
        Put `mark` on the row the cursor stands on, the row tmux's
        `input_osc_133` marks. Lillecarl/pyterm#502.

        It counts as a write, though nothing draws differently: a later
        freeze takes only the rows written since the one before.
        """
        number = self.pt_cursor_position.y
        self.page.data_buffer[number].marks |= mark
        self.touch(number)

    def highest_row(self) -> int:
        """
        The highest row a front end has to draw.

        That is the highest row of the buffer, or `max_y` when the
        buffer stops above it. A front end counts its rows with this,
        and it counts them on every frame.

        **It does not read the buffer.** `max(data_buffer)` walks every
        key, and the buffer holds the history: fifty thousand rows on a
        pane a person set up to scroll back a long way, once per frame.
        Lillecarl/pyterm#132.

        The search is the screen instead, and usually nothing at all. A
        row is written where the cursor stands or inside the scrolling
        region, and both are inside the screen, so **no row of the
        buffer sits above `line_offset + lines - 1`**. Once the screen
        has filled once, `line_offset` is `max_y - lines + 1` and that
        last row is `max_y` itself, so the loop below runs no times. It
        runs at most `lines` times on a screen that has not filled yet,
        whatever the history holds.

        `pyte/tests/test_the_top_of_the_buffer.py` is the proof: it
        hunts generated output for a row above the screen, and for an
        answer here that differs from reading the whole buffer.
        """
        data_buffer = self.page.data_buffer
        highest = self.max_y
        for row in range(highest + 1, self.line_offset + self.lines):
            if row in data_buffer:
                highest = row
        return highest

    # ------------------------------------------------------------------
    # The margins, and where the cursor says it is.
    #
    # DECSTBM names the first and the last row, DECSLRM the first and
    # the last column. Origin mode counts the cursor from the margins,
    # so what the cursor reports is not where it stands in the buffer.

    def set_margins(self, *params: int, **kwargs) -> None:
        """Selects top and bottom margins for the scrolling region.
        Margins determine which screen lines move during scrolling
        (see :meth:`index` and :meth:`reverse_index`). Characters added
        outside the scrolling region do not cause the screen to scroll.
        :param int top: the smallest line number that is scrolled.
        :param int bottom: the biggest line number that is scrolled.

        With the private marker the same final byte is XTRESTORE, which
        brings back the modes that XTSAVE put away. One byte, two
        commands, and the marker says which; xterm does the same.
        """
        if kwargs.get("private") is True:
            self.restore_modes(*params)
            return

        # A parameter that is missing and a parameter that is zero both
        # mean the default, which is the first row and the last. So
        # "CSI r" names the whole screen, and that is how a program
        # gives the screen back after it has used a region.
        first = _param(params, 0)
        last = _param(params, 1)

        # The parameters count from one and the margins count from
        # zero, and both stay on the screen.
        top = max(0, min((first or 1) - 1, self.lines - 1))
        bottom = max(0, min((last or self.lines) - 1, self.lines - 1))

        # Even though VT102 and VT220 require DECSTBM to ignore regions
        # of width less than 2, some programs (like aptitude for example)
        # rely on it. Practicality beats purity.
        if bottom - top < 1:
            return

        if top == 0 and bottom == self.lines - 1:
            # The whole screen is no region at all. `None` is what the
            # rest of the screen reads as "there is no region", the way
            # DECSLRM writes it for the columns.
            self.margins = None
        else:
            self.margins = Margins(top, bottom)

        # The cursor moves to the home position when the top and
        # bottom margins of the scrolling region (DECSTBM) changes.
        self.cursor_position()

    @property
    def left_right(self) -> tuple[int, int]:
        """
        The first and the last column of the scrolling region.

        Without margins the region is the whole width, so the answer is
        the first and the last column of the screen. Every caller then
        reads one pair and needs no test of its own.
        """
        margins = self.horizontal_margins
        if margins is None:
            return 0, self.columns - 1
        return margins

    @property
    def reported_column(self) -> int:
        """
        The column that the cursor stands on, counted from zero.

        A character in the last column leaves the cursor one column
        further, where it waits to wrap. The cursor still stands on the
        last column, and that is the column that a report names. With a
        right margin the wait sits one column after the margin instead.

        A program can put the cursor on that column itself, and then it
        really stands there. Only the wait folds back, so the flag
        decides and not the place.
        """
        column = self.pt_cursor_position.x
        _left, right = self.left_right
        if self.pending_wrap and column == right + 1:
            return right
        return min(column, self.columns - 1)

    @property
    def reported_position(self) -> tuple[int, int]:
        """
        The row and the column that a cursor report names, counted
        from one.

        Origin mode moves the origin to the corner of the scrolling
        region. It moves it for a report as well as for a move: a
        program that places the cursor at the corner and reads the
        position back has to read the corner. So the margins come off
        the answer while the mode is on.

        The two have to agree. `cursor_position` adds the margins to a
        place that a program writes, and this takes them off a place
        that a program reads.
        """
        row = self.pt_cursor_position.y - self.line_offset
        column = self.reported_column
        if PrivateMode.ORIGIN.flag in self.mode:
            top, _bottom = self.margins or Margins(0, self.lines - 1)
            left, _right = self.left_right
            row -= top
            column -= left
        return row + 1, column + 1

    def _cursor_is_between_the_left_and_right_margins(self) -> bool:
        """
        True when the cursor stands in the columns of the region.

        A line feed scrolls the region only from inside it, and the
        commands that insert or delete do nothing from outside it.
        Without margins the answer is always true.
        """
        if self.horizontal_margins is None:
            return True
        left, right = self.horizontal_margins
        return left <= self.pt_cursor_position.x <= right

    def set_left_right_margins(self, *params: int, **kwargs) -> None:
        """
        DECSLRM ("CSI Pl ; Pr s"): the columns of the scrolling region.

        The sequence works only while private mode 69 (DECLRMM) is set.
        Without the mode the same final byte names SCOSC, which saves
        the cursor. So a terminal reads one byte two ways, and the mode
        says which. xterm does the same.

        A region needs two columns, the way the rows of DECSTBM do, and
        the whole width is no region at all. The cursor goes home
        afterwards, which is what DECSTBM does as well.
        """
        if kwargs.get("private") is True:
            # XTSAVE. The private marker makes the same final byte put
            # modes away instead of naming a region.
            self.save_modes(*params)
            return

        if PrivateMode.LEFT_RIGHT_MARGIN.flag not in self.mode:
            # SCOSC. It saves what DECSC saves, and SCORC ("CSI u")
            # brings it back.
            self.save_cursor()
            return

        left = (_param(params, 0)) or 1
        right = (_param(params, 1)) or self.columns

        left = max(1, min(left, self.columns))
        right = max(1, min(right, self.columns))
        if right - left < 1:
            return

        if left == 1 and right == self.columns:
            self.horizontal_margins = None
        else:
            self.horizontal_margins = HorizontalMargins(left - 1, right - 1)

        self.cursor_position()

    def _reset_offset_and_margins(self) -> None:
        """
        Recalculate offset and move cursor (make sure that the bottom is
        visible.)
        """
        self.margins = None
        self.horizontal_margins = None

    # ------------------------------------------------------------------
    # The character sets.
    #
    # Two slots and a shift between them. `draw` translates through the
    # one that is in, so `charsets.py` holds the tables.

    #: The slot that each designator names. ``ESC ( <name>`` puts a set
    #: into G0, and so on up to ``ESC + <name>`` and G3.
    SLOTS = {"(": 0, ")": 1, "*": 2, "+": 3}

    def define_charset(self, code: str, mode: str = "(") -> None:
        """Put a character set into one of the four slots.

        :param str code: the name of the set, from ``charsets.MAPS``
                         -- anything else is ignored.
        :param str mode: ``"("``, ``")"``, ``"*"`` or ``"+"``, which
                         name G0, G1, G2 and G3.

        ``ESC ( 0`` picks the line drawing set of the DEC terminals,
        which is how a program without a Unicode font draws a box.
        ``ESC ( A`` and the eleven names beside it pick a national
        replacement set, and ``ESC ( >`` the DEC technical set.

        **A national set applies whatever DECNRCM says.** kitty,
        WezTerm, libvterm, Ghostty and xterm.js all draw the pound
        sign for ``ESC ( A #`` with the mode off; xterm alone gates it
        and Alacritty has no national sets at all. Five against one is
        a rule and not a choice, the same reading `charsets.py` makes
        of the newline symbol. Lillecarl/pyterm#113.

        .. warning:: User-defined charsets are currently not supported.
        """
        slot = self.SLOTS.get(mode)
        if slot is not None and code in cs.MAPS:
            self.g_charsets[slot] = cs.MAPS[code]

    # ------------------------------------------------------------------
    # Turning a mode on and off.
    #
    # `self.mode` holds both kinds, with a private one shifted; see
    # `modes.py`. The alternate screen hangs off three of them, so the
    # swap of the two pages is here as well.

    def set_mode(self, *modes, **kwargs) -> None:
        # Private mode codes are shifted, to be distingiushed from non
        # private ones.
        if kwargs.get("private"):
            modes = tuple(flag_of(mode) for mode in modes if self._carries(mode))

        for group in ONE_OF_A_GROUP:
            chosen = [mode for mode in modes if mode in group]
            if chosen:
                self.mode.difference_update(group)
                modes = (*(mode for mode in modes if mode not in group), chosen[-1])

        self.mode.update(modes)

        if PrivateMode.CURSOR_BLINK.flag in modes:
            self.set_cursor_blink(True)

        if PrivateMode.SAVE_CURSOR.flag in modes:
            self.save_cursor()

        # The program asked to be told the size in band. Tell it now,
        # so that it need not ask separately. (kitty answers a repeated
        # set the same way.)
        if PrivateMode.INBAND_RESIZE.flag in modes:
            self.notify_of_resize()

        # DECCOLM takes the page to 132 columns, clears it and puts the
        # cursor home.
        if PrivateMode.COLUMNS_132.flag in modes and self._may_change_the_page_width():
            self._ask_for_page_width(self.WIDE_PAGE)

        # According to `vttest`, DECOM should also home the cursor, see
        # vttest/main.c:303.
        if PrivateMode.ORIGIN.flag in modes:
            self.cursor_position()

        # Make the cursor visible.
        if PrivateMode.SHOW_CURSOR.flag in modes:
            self.page.show_cursor = True

        # On "\e[?1049h", enter alternate screen mode. Backup the current
        # state. "?47" and "?1047" name the same screen; they are what a
        # program that predates "?1049" sends.
        taken_by = self._alternate_screen_modes(modes)
        if taken_by and not self._original_screen:
            self.extra_cursors.clear()
            # "?1049" saves the cursor of the first screen, the same
            # way "ESC 7" does: the place, the rendition and the
            # character sets all come back with it. The two older modes
            # save nothing.
            if PrivateMode.ALTERNATE_SCREEN_WITH_CURSOR.flag in taken_by:
                self.save_cursor()

            # Where the cursor stands, as a row of the screen rather
            # than a row of the buffer. Taking the other screen moves
            # the buffer under it.
            held_column = self.pt_cursor_position.x
            held_row = self.pt_cursor_position.y - self.line_offset

            self._original_screen = self.page
            self._original_screen_vars = {v: getattr(self, v) for v in self.swap_variables}
            # The scrolling region belongs to the terminal and not to
            # one of its screens, so it survives the switch. xterm and
            # kitty both keep it.
            margins = self.margins
            horizontal_margins = self.horizontal_margins

            # "?1049" clears the screen it takes. The two older modes
            # do not, so they find what the last visit left.
            keeps_the_content = (
                PrivateMode.ALTERNATE_SCREEN_WITH_CURSOR.flag not in taken_by and self._alternate_screen is not None
            )
            if keeps_the_content:
                # The buffer is replaced rather than written into, so
                # both sets of rows have to say so: the ones a reader
                # holds, and the ones that take their numbers.
                # Lillecarl/pyterm#128.
                self.touch_everything()
                self.page = self._alternate_screen
                for name, value in self._alternate_screen_vars.items():
                    setattr(self, name, value)
                self.touch_everything()
                self._alternate_screen = None
                self._alternate_screen_vars = {}

                # The cursor is not part of what the screen held, so
                # the wait for a wrap on the other screen goes away.
                self.pending_wrap = False
                # A screen carries no rendition and no link of its own:
                # its cells hold the ones they were drawn with.
                self._reset_rendition()
            else:
                self._reset_screen()
                # What "ESC 7" saved on the alternate screen comes back
                # with the screen. "?1049h" clears the content, and it
                # does not touch the saved cursor: xterm keeps one per
                # screen, for the life of the terminal, so a program
                # that takes the alternate screen again finds the save
                # that the last one left.
                #
                # kitty, WezTerm, Alacritty, libvterm, Ghostty and
                # xterm.js all give that save back. Only ptterm sent
                # the cursor home instead.
                #
                # It is the list the leave put away, so a save on the
                # alternate screen writes into that one and not into
                # the list the first screen holds.
                self.savepoints = self._alternate_screen_vars.get("savepoints", [])

                # The alternate screen has its own, empty kitty keyboard
                # flag stack and its own graphics state. (The main screen
                # state is restored by the swap variables when leaving
                # the alternate screen.)
                self.kitty_flags_stack = ()
                self.graphics = GraphicsState()
                self.text_sizes = TextSizes()

            self.margins = margins
            self.horizontal_margins = horizontal_margins

            # Every one of the three leaves the cursor where it
            # stands. xterm does, and its own description of "?1049"
            # is a save, a switch and a clear, with no move. Alacritty,
            # Ghostty, libvterm and xterm.js leave it too; kitty and
            # WezTerm put it home. Lillecarl/pyterm#36.
            self.pt_cursor_position.x = held_column
            self.pt_cursor_position.y = held_row + self.line_offset
            self.ensure_bounds()

    def reset_mode(self, *modes_args, **kwargs) -> None:
        """Resets (disables) a given list of modes.

        :param list modes: modes to reset -- hopefully, each mode is a
                           member of `AnsiMode` or the `flag` of a
                           `PrivateMode`.
        """
        modes = list(modes_args)

        # Private mode codes are shifted, to be distingiushed from non
        # private ones.
        if kwargs.get("private"):
            modes = [mode << 5 for mode in modes]

        if PrivateMode.SYNCHRONIZED_OUTPUT.flag in modes and self.draws_a_frame:
            self.frames_drawn += 1

        self.mode.difference_update(modes)
        for group in ONE_OF_A_GROUP:
            if not group.isdisjoint(modes):
                self.mode.difference_update(group)

        if PrivateMode.CURSOR_BLINK.flag in modes:
            self.set_cursor_blink(False)

        if PrivateMode.SAVE_CURSOR.flag in modes:
            self.restore_cursor()

        # DECLRMM off takes the columns of the region away. The region
        # is the whole width again, and a later DECSLRM does nothing
        # until a program sets the mode again.
        if PrivateMode.LEFT_RIGHT_MARGIN.flag in modes:
            self.horizontal_margins = None

        # Lines below follow the logic in :meth:`set_mode`.
        if PrivateMode.COLUMNS_132.flag in modes and self._may_change_the_page_width():
            self._ask_for_page_width(self.NARROW_PAGE)

        if PrivateMode.ORIGIN.flag in modes:
            self.cursor_position()

        # Hide the cursor.
        if PrivateMode.SHOW_CURSOR.flag in modes:
            self.page.show_cursor = False

        # On "\e[?1049l", restore from alternate screen mode. "?47" and
        # "?1047" give the screen back as well.
        given_back = self._alternate_screen_modes(modes)
        if self._original_screen and given_back:
            self.extra_cursors.clear()
            restores_the_cursor = PrivateMode.ALTERNATE_SCREEN_WITH_CURSOR.flag in given_back
            row = self.pt_cursor_position.y - self.line_offset
            column = self.pt_cursor_position.x
            # The wait travels with the cursor it belongs to.
            # `pending_wrap` is a swap variable, so the screen that
            # comes back would otherwise bring the wait it was taken
            # with -- which is the wait of a cursor that is not the one
            # being kept. Lillecarl/pyterm#37.
            waiting = self.pending_wrap

            # The screen that is given back is kept, not thrown away:
            # a terminal has one alternate screen for its whole life
            # and hands it back with what it held. "?1047" is the
            # exception. xterm clears the alternate screen before it
            # switches back, and libvterm does the same; kitty keeps it.
            if PrivateMode.ALTERNATE_SCREEN_AGAIN.flag in given_back:
                self._alternate_screen = None
                self._alternate_screen_vars = {}
            else:
                self._alternate_screen = self.page
                self._alternate_screen_vars = {name: getattr(self, name) for name in self.swap_variables}

            # The rows of the screen that is being left, and then the
            # rows of the one that comes back. Lillecarl/pyterm#128.
            self.touch_everything()
            for k, v in self._original_screen_vars.items():
                setattr(self, k, v)
            self.page = self._original_screen
            self.touch_everything()
            # Any of the three gives the page back, so none of them is
            # set after. Lillecarl/pyterm#858.
            self.mode.difference_update(self._ALTERNATE_SCREEN_MODES)

            self._original_screen = None
            self._original_screen_vars = {}

            # A link that the program on the alternate screen left open
            # belongs to that screen. Without this, everything the shell
            # writes afterwards is a link to whatever it opened.
            self.set_hyperlink("")

            if restores_the_cursor:
                # The same as "ESC 8". With nothing saved it is the
                # home position, and the character sets of the start.
                self.restore_cursor()
            else:
                # "?47" and "?1047" save no cursor, so the cursor stays
                # where the program that drew the alternate screen left
                # it -- and a cursor that waits to wrap keeps waiting.
                self.pt_cursor_position.y = row + self.line_offset
                self.pt_cursor_position.x = column
                self.ensure_bounds()

                # And then the wait, for the reason `restore_cursor`
                # gives: `ensure_bounds` is the one place that says a
                # move ends the wait, and it folds the column in with
                # it. Giving a screen back is not a move.
                if waiting:
                    self.pt_cursor_position.x = column
                    self.pending_wrap = True

    #: The private modes that name the alternate screen. "?1049" also
    #: saves the cursor; the two older ones do not.
    _ALTERNATE_SCREEN_MODES = (
        PrivateMode.ALTERNATE_SCREEN_WITH_CURSOR.flag,
        PrivateMode.ALTERNATE_SCREEN_AGAIN.flag,
        PrivateMode.ALTERNATE_SCREEN.flag,
    )

    @classmethod
    def _alternate_screen_modes(cls, modes) -> list[int]:
        "The modes of this list that name the alternate screen."
        return [mode for mode in cls._ALTERNATE_SCREEN_MODES if mode in modes]

    @property
    def in_alternate_screen(self) -> bool:
        return bool(self._original_screen)

    def shift_in(self) -> None:
        "SI, also called LS0: the letters come from G0."
        self.gl = 0

    def shift_out(self) -> None:
        "SO, also called LS1: the letters come from G1."
        self.gl = 1

    def locking_shift_2(self) -> None:
        'LS2 ("ESC n"): the letters come from G2.'
        self.gl = 2

    def locking_shift_3(self) -> None:
        'LS3 ("ESC o"): the letters come from G3.'
        self.gl = 3

    def single_shift_2(self) -> None:
        """
        SS2 ("ESC N"): the **next character alone** comes from G2.

        `draw` spends it. A single shift that nothing draws after it
        stays waiting, which is what a VT220 does: the shift belongs to
        the next graphic character and not to the next byte.
        """
        self.single_shift = 2

    def single_shift_3(self) -> None:
        'SS3 ("ESC O"): the next character alone comes from G3.'
        self.single_shift = 3

    # ------------------------------------------------------------------
    # Drawing.
    #
    # The one hot path of this file. Everything it needs is read as a
    # field, and the wait to wrap is the state it keeps between calls.

    def repair_wide_char(self, row, column: int) -> None:
        """
        Take away the half of a double width character that an edit at
        `column` leaves on its own.

        A double width character lives in two cells: the character in
        the first and an empty string in the second. An edit that
        touches one of the two leaves half a character behind. No
        terminal draws that, so the other half goes away as well.

        The two cells around `column` are the ones an edit can break:
        the cell before it and the cell itself.
        """
        columns = self.columns
        for position in (column - 1, column):
            if position < 0 or position >= columns:
                continue
            cell = row.get(position)
            if cell is None:
                continue
            if cell.width > 1:
                # The empty second half has to follow.
                after = row.get(position + 1)
                if position + 1 >= columns or after is None or after.char != "":
                    row.pop(position, None)
            elif cell.char == "":
                # The character has to come before.
                before = row.get(position - 1)
                if position == 0 or before is None or before.width < 2:
                    row.pop(position, None)

    def draw(self, chars: str) -> None:
        """
        Draw characters.
        `chars` is supposed to *not* contain any special characters.
        No newlines or control codes.
        """
        sizes = self.text_sizes
        if (sizes.blocks or sizes.dec_line is not None) and not sizes.drawing:
            self._draw_among_blocks(chars)
            return

        # Aliases for variables that are used more than once in this function.
        # Local lookups are always faster.
        # (This draw function is called for every printable character that a
        # process outputs; it should be as performant as possible.)
        page = self.page
        data_buffer = page.data_buffer
        cursor_position = self.pt_cursor_position
        cursor_position_x = cursor_position.x
        cursor_position_y = cursor_position.y

        in_irm = AnsiMode.INSERT_REPLACE in self.mode
        char_cache = _CHAR_CACHE
        columns = self.columns
        wide_chars = self._wide_chars
        _left, right_margin = self.left_right

        # The marks that SPA and DECSCA put on what comes next. Nearly
        # no program sets one, so the cells stay in the cache that
        # holds no mark and cost nothing.
        protection = self.protection
        if protection:
            char_cache = _PROTECTED_CHAR_CACHE
            key_tail = (self._appearance, protection)
            self._protected_chars = True
        else:
            key_tail = (self._appearance,)

        # The characters this appearance draws, kept from draw to
        # draw. The loop below asks for every character it draws, and
        # nearly every one is a character it drew before.
        try:
            cells_of_kind = self._cell_caches[key_tail]
        except KeyError:
            if len(self._cell_caches) > 256:
                self._cell_caches.clear()
            cells_of_kind = self._cell_caches[key_tail] = {}

        # What REP repeats. It is kept before the translation, so that
        # a repeat travels the same road the character did.
        if chars:
            self.last_character = chars[-1]

        # Translating a given character.
        #
        # The single shift is tested and not the slot, so the usual
        # path is one comparison against None and the same `translate`
        # this always did.
        if self.single_shift is None:
            chars = chars.translate(self.g_charsets[self.gl])
        else:
            chars = chars[0].translate(self.g_charsets[self.single_shift]) + chars[1:].translate(
                self.g_charsets[self.gl]
            )
            self.single_shift = None

        # The column after the last one a character may take. The loop
        # works it out for each character it draws.
        edge = columns

        # Only the first character of a run can find the cursor waiting
        # to wrap. After that the loop has placed the cursor itself.
        waiting_to_wrap = self.pending_wrap

        # The row this run starts on. A run that wraps writes to the
        # rows below as well, and the cursor only ever moves down while
        # it draws, so the rows this run changed are the ones from here
        # to wherever the cursor ends up. Counting them after the loop
        # keeps the loop itself, which runs once per character, exactly
        # as it was. Lillecarl/pyterm#128.
        first_row = cursor_position_y
        first_column = cursor_position_x

        # The rows this run changed, for the version count below. A
        # run that writes what is already there changes nothing, and
        # the readers keep what they built: a frame after a program
        # repaints its screen then rebuilds one row. Nearly every run
        # stays on one row, so the common case is two numbers and no
        # allocation. Lillecarl/pyterm#128.
        changed_first = -1
        changed_last = -1
        # A double width character or a combining mark took a path
        # below that this narrowing does not follow cell by cell, so
        # the run counts the way it always did. The common case above
        # is what narrows, and this costs it nothing.
        changed_exotic = False

        # Grapheme clusters, DEC 2027. The first character of a run can
        # join the cell an earlier run drew, and so can the one after a
        # character that opens a cluster: both go the long way, which
        # asks. A first character in ASCII is not asked: it joins only a
        # prepended sign, and every keystroke would pay for the question.
        # Lillecarl/pyterm#800.
        clusters = PrivateMode.GRAPHEME_CLUSTERS.flag in self.mode
        ask_first = clusters and chars >= "\x80"

        index = 0
        count = len(chars)
        while index < count:
            # The common run first: characters one column wide that fit
            # on the row the cursor is on, with nothing wide anywhere on
            # the screen. `_draw_on_row` takes as many as it can, and
            # the loop below draws the one it stopped at.
            if not waiting_to_wrap and not wide_chars and not in_irm and not ask_first:
                edge = right_margin + 1 if cursor_position_x <= right_margin else columns
                started = index
                cursor_position_x, index, wrote = _draw_on_row(
                    data_buffer[cursor_position_y], cursor_position_x, chars, index, edge, cells_of_kind
                )
                if index != started:
                    if wrote:
                        if changed_first < 0:
                            changed_first = changed_last = cursor_position_y
                        elif cursor_position_y < changed_first:
                            changed_first = cursor_position_y
                        elif cursor_position_y > changed_last:
                            changed_last = cursor_position_y
                    waiting_to_wrap = cursor_position_x >= edge
                    if index == count:
                        break
            char = chars[index]
            index += 1

            # Create 'Cell' instance. A character that can join the
            # cluster before it stays out of what the quick path reads.
            try:
                pt_char = cells_of_kind[char]
            except KeyError:
                pt_char = char_cache[(char, *key_tail)]
                if char not in NARROW_JOINERS:
                    cells_of_kind[char] = pt_char
            char_width = pt_char.width
            joinable = ask_first
            ask_first = clusters and char in CLUSTER_OPENERS

            # A character that does not fit in what is left of the line
            # goes to the next line when auto wrap mode is on, and takes
            # the place at the right edge when it is off. A double width
            # character needs two columns, so it moves one column
            # earlier than a narrow one.
            #
            # A right margin is the edge of the line. A cursor that
            # stands right of the margin keeps the edge of the screen,
            # because a program that draws there draws outside the
            # region.
            # The column after the margin is where the wait to wrap
            # sits, so a cursor that waits there counts as inside. A
            # cursor that a program put on that column does not.
            if cursor_position_x <= right_margin or (waiting_to_wrap and cursor_position_x == right_margin + 1):
                edge = right_margin + 1
            else:
                edge = columns

            if char_width > 0 and (joinable or (clusters and char in JOINERS)):
                moved = self._join_cluster(data_buffer[cursor_position_y], cursor_position_x, char, edge)
                if moved is not None:
                    changed_exotic = True
                    if moved and not wide_chars:
                        wide_chars = self._wide_chars = True
                    cursor_position_x += moved
                    waiting_to_wrap = cursor_position_x >= edge
                    continue

            # A cursor that waits to wrap wraps, wherever it stands.
            # Almost always it stands one past the edge and the test
            # above says the same thing; a tab stop move is the one
            # thing that moves a waiting cursor without ending the
            # wait, and then the flag is the only thing that knows.
            # xterm reads it this way: after `CSI Z` the cursor really
            # is a tab stop back -- a `CSI D` from there lands one
            # column left of it -- and the next character wraps anyway.
            # Lillecarl/pyterm#108.
            if char_width > 0 and (waiting_to_wrap or cursor_position_x + char_width > edge):
                if PrivateMode.AUTOWRAP.flag in self.mode:
                    # The moves below read the cursor from the screen,
                    # and this loop keeps it in a local. Write it back
                    # first, so that a carriage return finds the column
                    # that the last character left.
                    cursor_position.x = cursor_position_x
                    self.carriage_return()
                    self.linefeed()
                    cursor_position = self.pt_cursor_position
                    cursor_position_x = cursor_position.x
                    cursor_position_y = cursor_position.y

                    self.set_wrapped(cursor_position_y)
                else:
                    cursor_position_x = edge - char_width

            # If Insert mode is set, new characters move old characters to
            # the right, otherwise terminal is in Replace mode and new
            # characters replace old characters at cursor position.
            if in_irm:
                cursor_position.x = cursor_position_x
                self.insert_characters(max(0, char_width))

            row = data_buffer[cursor_position_y]
            if char_width == 1:
                # A write over one half of a double width character
                # leaves the other half on its own. Only a cell that
                # holds a half needs the repair, so the test stays
                # here, and a screen that never saw such a character
                # does not even look.
                if wide_chars:
                    broken = row.get(cursor_position_x)
                    if broken is not pt_char:
                        row[cursor_position_x] = pt_char
                        if broken is not None and (broken.char == "" or broken.width > 1):
                            self.repair_wide_char(row, cursor_position_x)
                            self.repair_wide_char(row, cursor_position_x + 1)
                        if changed_first < 0:
                            changed_first = changed_last = cursor_position_y
                        elif cursor_position_y < changed_first:
                            changed_first = cursor_position_y
                        elif cursor_position_y > changed_last:
                            changed_last = cursor_position_y
                # A cell that already holds this exact object draws
                # nothing new, so it is left alone and counts nothing.
                # The object says what the cell is made of -- the
                # character, the appearance, the marks -- and the same
                # object draws the same cell. A cell nobody wrote is
                # absent, so it always draws. The lookup reads the row
                # directly rather than calling `get`, which is what
                # keeps one draw of one cell this cheap.
                else:
                    try:
                        same = row[cursor_position_x] is pt_char
                    except KeyError:
                        same = False
                    if not same:
                        row[cursor_position_x] = pt_char
                        if changed_first < 0:
                            changed_first = changed_last = cursor_position_y
                        elif cursor_position_y < changed_first:
                            changed_first = cursor_position_y
                        elif cursor_position_y > changed_last:
                            changed_last = cursor_position_y
            elif char_width > 1:  # 2
                # Double width character. Put an empty string in the second
                # cell, because this is different from every character and
                # causes the render engine to clear this character, when
                # overwritten.
                row[cursor_position_x] = pt_char
                row[cursor_position_x + 1] = char_cache[("", *key_tail)]
                self.repair_wide_char(row, cursor_position_x)
                self.repair_wide_char(row, cursor_position_x + 2)
                if not wide_chars:
                    wide_chars = self._wide_chars = True
                changed_exotic = True
            elif char_width == 0:
                # A mark of no width of its own belongs to the character
                # before it. See:
                # https://en.wikipedia.org/wiki/Unicode_equivalence
                # The cell before can be the empty second half of a
                # double width character. The character itself then sits
                # one cell further back.
                previous = cursor_position_x - 1
                cell = row.get(previous)
                if cell is not None and cell.char == "":
                    previous -= 1
                    cell = row.get(previous)
                # A cell that an erase left holds no character, so a
                # mark has nothing to hang on and goes away. kitty and
                # WezTerm both drop it there.
                if previous >= 0 and cell is not None and not isinstance(cell, ErasedCell):
                    # The mark belongs to the cell that is there, so it
                    # keeps the marks of that cell and not the ones
                    # that are set now.
                    marks = protection_of(cell)
                    if marks:
                        row[previous] = _PROTECTED_CHAR_CACHE[cell.char + pt_char.char, cell.appearance, marks]
                    else:
                        row[previous] = _CHAR_CACHE[cell.char + pt_char.char, cell.appearance]
                    changed_exotic = True
            else:  # char_width < 0
                # (Should not happen.)
                char_width = 0

            # .. note:: We can't use :meth:`cursor_forward()`, because that
            #           way, we'll never know when to linefeed.
            cursor_position_x += char_width

            # This character filled the edge column, so the next one
            # starts the line below.
            waiting_to_wrap = cursor_position_x >= edge

        # Update max_y. (Don't use 'max()' for comparing only two values, that
        # is less efficient.)
        if cursor_position_y > self.max_y:
            self.max_y = cursor_position_y

        cursor_position.x = cursor_position_x
        # A run that draws nothing leaves the wait as it was, and it
        # changed no row either.
        if chars:
            self.pending_wrap = waiting_to_wrap
            if self.graphics.placements:
                self._cover_the_run(first_row, first_column, cursor_position_y, cursor_position_x)
            if in_irm or changed_exotic:
                # Nearly every run stays on one row, so that case is
                # written out rather than called. A run that began with the
                # cursor waiting to wrap counts the row it came from as
                # well, which costs a reader one row it need not have
                # drawn and never costs it a row it should have.
                if cursor_position_y == first_row:
                    self.writes += 1
                    self.written_at[first_row] = self.writes
                else:
                    self.touch_rows(range(first_row, cursor_position_y + 1))
            elif changed_first >= 0:
                # Only the rows that changed count. A run that wrote
                # what is already there changed no row, and the readers
                # keep what they built.
                if changed_first == changed_last:
                    self.writes += 1
                    self.written_at[changed_first] = self.writes
                else:
                    self.touch_rows(range(changed_first, changed_last + 1))

    def _join_cluster(self, row: Row, x: int, char: str, edge: int) -> int | None:
        """
        Put `char` in the cell left of column `x` when it belongs to the
        grapheme cluster there, and say how many columns the cursor
        moves: 1 when the cluster grew a column, as a flag's second half
        does. None leaves `char` a cell of its own: no cluster takes it,
        or the cluster would grow past `edge` or onto a cell it does not
        own. Lillecarl/pyterm#800.
        """
        previous = x - 1
        cell = row.get(previous)
        if cell is not None and cell.char == "":
            previous -= 1
            cell = row.get(previous)
        if previous < 0 or cell is None or not cell.char or isinstance(cell, ErasedCell):
            return None
        # Asked only where a join can be, so text and CJK pay nothing.
        if (char not in JOINERS and cell.char[-1] not in CLUSTER_OPENERS) or not joins(cell.char, char):
            return None
        cluster = cell.char + char
        grown = character_width(cluster) - cell.width
        if grown < 0 or grown > 1 or (grown and (previous + cell.width != x or x + 1 > edge)):
            return None
        marks = protection_of(cell)
        if marks:
            row[previous] = _PROTECTED_CHAR_CACHE[cluster, cell.appearance, marks]
        else:
            row[previous] = _CHAR_CACHE[cluster, cell.appearance]
        if grown:
            row[x] = _CHAR_CACHE["", cell.appearance]
            self.repair_wide_char(row, x + 1)
        return grown

    def _cover_the_run(self, first_row: int, first_column: int, last_row: int, last_column: int) -> None:
        "Tell the images which cells a run of text drew over."
        cover = self.graphics.cover
        if first_row == last_row:
            cover(first_row, first_row, first_column, last_column)
            return
        cover(first_row, first_row, first_column, self.columns)
        if last_row > first_row + 1:
            cover(first_row + 1, last_row - 1, 0, self.columns)
        cover(last_row, last_row, 0, last_column)

    def _leave_the_pending_wrap(self) -> None:
        """
        Bring a cursor that sits past the last column back onto it.

        A character written in the last column leaves the cursor one
        column further, which is what makes the next character wrap.
        A move of the cursor ends that wait, so the cursor lands on the
        last column and not past it.

        With a right margin the wait sits one column after the margin,
        which is a column of the screen like any other. So the flag
        says where the cursor came from, and the place does not.

        **Only a cursor that is really past the edge comes back.** A
        tab stop move carries the wait to a column that is not the
        edge (Lillecarl/pyterm#108), and folding there would take a
        column off a cursor that never gained one.
        """
        if self.pending_wrap:
            _left, right = self.left_right
            if self.pt_cursor_position.x == right + 1:
                self.pt_cursor_position.x -= 1
            self.pending_wrap = False

    def carriage_return(self) -> None:
        """
        Move the cursor to the beginning of the current line.

        With a left margin the beginning is the margin. A cursor that
        stands left of the margin goes to the first column instead, so
        a program that draws outside the region keeps that column.
        """
        left, _right = self.left_right
        if self.pt_cursor_position.x < left:
            left = 0
        self.pt_cursor_position.x = left
        # A move of the cursor ends the wait to wrap.
        self.pending_wrap = False

    # ------------------------------------------------------------------
    # Moving the screen over the buffer.
    #
    # A region that starts at the first row scrolls the top of the
    # screen away, so the screen slides down and the rows it leaves
    # become the history. Any other region carries a rectangle, and the
    # rows inside it move with nothing kept.
    # The history is pruned from `history_floor` and never walked whole.

    def index(self) -> None:
        """Move the cursor down one line in the same column. If the
        cursor is at the last line, create a new line at the bottom.
        """
        # A character at the right edge leaves the cursor one column
        # past the line, which is where the next one wraps from. A move
        # down takes the cursor out of that place: the column it lands
        # in is the last one.
        self._leave_the_pending_wrap()

        margins = self.margins

        # When scrolling over the full screen height -> keep history.
        # A left or a right margin makes the region narrower than the
        # screen, and a rectangle carries no history.
        if margins is None and self.horizontal_margins is None:
            # Simply move the cursor one position down.
            cursor_position = self.pt_cursor_position

            # A linefeed on the last row of the screen brings a new
            # line in. Anywhere else it only moves the cursor, and the
            # row below is already there.
            brings_a_line_in = cursor_position.y - self.line_offset == self.lines - 1

            cursor_position.y += 1

            # A new line takes the background that is set. That is what
            # `bce` means, and the terminfo entry of a pane claims it.
            # A scrolling region already paints the line it brings in,
            # so without this the same linefeed paints or does not paint
            # by whether a program has set a region.
            if brings_a_line_in:
                self._erase_row(cursor_position.y)

            self.max_y = max(self.max_y, cursor_position.y)

            # Cleanup the history, but only every 100 calls.
            #
            # **The alternate screen prunes on every line.** It keeps
            # no history at all, so a linefeed that scrolls it leaves
            # exactly one row behind, and waiting for the hundredth
            # would leave a hundred rows for copy mode to offer. One
            # row is one `pop`, which is cheaper than the count that
            # decides whether to look. Lillecarl/pyterm#134.
            #
            # The field and not `in_alternate_screen`: this runs once
            # per line a program prints, and the property costs a
            # Python call there.
            if self._original_screen is not None:
                self._remove_old_lines_from_history()
            else:
                self._history_cleanup_counter += 1
                if self._history_cleanup_counter == 100:
                    self._remove_old_lines_from_history()
                    self._history_cleanup_counter = 0
        else:
            # Move cursor down, but scroll in the scrolling region.
            top, bottom = margins or Margins(0, self.lines - 1)

            if self.pt_cursor_position.y - self.line_offset != bottom:
                self.cursor_down()
            elif self._cursor_is_between_the_left_and_right_margins():
                self._scroll_the_region_up(top, bottom, 1)
            # Outside the columns of the region the cursor stays where
            # it is, and nothing scrolls.

    def scroll_up(self, count: int | None = None) -> None:
        """
        SU ("CSI Ps S"): move the lines of the scrolling region up.

        The cursor does not move. This is what a program sends to
        scroll a region without a linefeed.
        """
        self._scroll_region(count or 1)

    def scroll_down(self, *params: int, private: object = False, **kwargs) -> None:
        """
        SD ("CSI Ps T"): move the lines of the scrolling region down.

        The cursor does not move.

        With the private marker the same final byte is RM_Title
        ("CSI > Ps T"), which takes a title mode away. xterm reads the
        two apart by the marker.
        """
        if private == ">":
            self.titles.change_modes(params, False)
            return
        count = params[0] if params else None
        self._scroll_region(-(count or 1))

    def _scroll_region(self, amount: int) -> None:
        """
        Move the lines of the scrolling region by `amount`.

        A positive amount moves them up, which is what SU asks for. The
        lines that come in are empty.
        """
        top, bottom = self.margins or Margins(0, self.lines - 1)
        if amount > 0:
            self._scroll_the_region_up(top, bottom, amount)
        else:
            self._move_rows(top, bottom, amount)

    def _scroll_the_region_up(self, top: int, bottom: int, amount: int) -> None:
        """
        Move the rows of the region up by `amount`, and keep the rows
        that leave the top of the screen as the history.

        **A region that starts at the first row feeds the scrollback.**
        Every terminal that holds one says so: kitty takes
        `margin_top == 0` on the main screen (`screen.c`,
        `add_to_history`), xterm `top_marg == 0` with no left or right
        margin (`util.c`, `scroll_all_lines`), Alacritty
        `region.start == 0` (`grid/mod.rs`, `scroll_up`), Ghostty
        `scrolling_region.top == 0` (`Terminal.zig`, `index` and
        `scrollUp`) and libvterm `rect.start_row == 0` over the full
        width (`screen.c`, `premove`). A region below the first row
        keeps nothing, and neither does a left or a right margin,
        because that carries a rectangle and not whole lines.

        **Neither does the alternate screen.** Nothing above it can be
        read, so sliding the screen over the buffer there only makes
        rows for the prune to take again, one per scrolled row.
        Ghostty says it in as many words (`Terminal.zig`: "creating
        scrollback is pure overhead"), and kitty gates on
        `linebuf == main_linebuf`. vim measures it: 641 scrolls of a
        region on the alternate screen, and each one paid for a row
        that nobody would ever see.

        This is what codex needs. Its ratatui viewport prints a
        finished message by setting a region from the first row to the
        row above the composer and feeding lines at the bottom of it,
        so every line of the transcript leaves through the top of a
        region. Lillecarl/pyterm#425.
        """
        if top == 0 and self.horizontal_margins is None and self._original_screen is None:
            self._slide_the_screen_under_the_region(bottom, amount)
        else:
            self._move_rows(top, bottom, amount)

    def _slide_the_screen_under_the_region(self, bottom: int, amount: int) -> None:
        """
        Scroll the region from the first row to `bottom` up by `amount`,
        and leave the rows that go out of the top as history.

        The screen slides down over the buffer, the way it does with no
        region at all, so the rows of the region need no move: they are
        the same rows of the buffer, one row higher on the screen. The
        rows under the region are fixed on the screen, so each of them
        moves one row down the buffer to stay where it is.

        A count past the height of the region stops at that height,
        which is what `_move_rows` does and what xterm (`util.c`,
        `limit = bot_marg - top_marg + 1`), Alacritty (`grid/mod.rs`,
        `min(lines, region.end - region.start)`) and Ghostty
        (`Terminal.zig`, `@min(count, region_height)`) do. kitty alone
        counts rows rather than the region and puts the rest in the
        history as blanks.
        """
        lines = self.lines
        data_buffer = self.data_buffer
        cursor_position = self.pt_cursor_position

        # There is no room above the screen until `max_y` reaches the
        # last row, because `line_offset` is `max_y - lines + 1`. A
        # program that scrolls a region is using the whole height of
        # the screen, though: the rows under the region are on it, and
        # the row that leaves the top of it has to go somewhere. So say
        # the screen has filled, and then it has room.
        #
        # Without this the first scrolls of a fresh screen dropped
        # their rows, where every other terminal kept them: a screen is
        # always `lines` rows tall to them, and this "not filled once"
        # state is ours alone. Lillecarl/pyterm#426.
        if self.max_y < lines - 1:
            self.max_y = lines - 1

        for _step in range(min(amount, bottom + 1)):
            line_offset = self.line_offset
            self.max_y += 1
            cursor_position.y += 1

            # From the bottom, so that a row is read before the row
            # above it takes its place.
            for row in range(lines - 1, bottom, -1):
                line = data_buffer.get(row + line_offset)
                if line is None:
                    data_buffer.pop(row + line_offset + 1, None)
                else:
                    data_buffer[row + line_offset + 1] = line
            # From the row after the blank one: `_erase_row` touches
            # that one itself, and a row counted twice is a row every
            # reader rebuilds twice.
            self.touch_rows(range(bottom + line_offset + 2, lines + line_offset + 1))

            # The row that comes in at the bottom of the region, and
            # the row under it, whose predecessor that blank row now is.
            self._erase_row(bottom + line_offset + 1)
            self._forget_the_wrap_marks([bottom + line_offset + 2])

            # The row at the top of the region keeps its mark, because
            # the line above it went into the history and is still
            # there to continue. That is the whole point of this path.

            # The images of the fixed rows move with them. The range is
            # where they land, so that one on the last row is not read
            # as having scrolled out.
            self.graphics.scroll(bottom + line_offset + 1, lines + line_offset, -1)
            self.text_sizes.scroll(bottom + line_offset + 1, lines + line_offset, -1)

            # Only the first screen reaches here, so this is the count
            # `index` keeps and never the alternate screen's prune on
            # every row.
            self._history_cleanup_counter += 1
            if self._history_cleanup_counter == 100:
                self._remove_old_lines_from_history()
                self._history_cleanup_counter = 0

    def _move_rows(self, top: int, bottom: int, amount: int) -> None:
        """
        Move the rows from `top` to `bottom` by `amount` rows.

        A positive amount moves them up. The rows that come in are
        empty, and the ones that go out are dropped, so this keeps no
        history. The rows are counted from the top of the screen.

        Left and right margins hold the move to the columns between
        them. The cells outside them stay where they are, so the move
        carries a rectangle and not whole lines.
        """
        steps = min(abs(amount), bottom - top + 1)
        if steps == 0:
            return

        if amount > 0:
            rows = range(top, bottom + 1)
            source = steps
        else:
            rows = range(bottom, top - 1, -1)
            source = -steps

        line_offset = self.line_offset
        data_buffer = self.data_buffer
        horizontal = self.horizontal_margins
        region = range(top + line_offset, bottom + line_offset + 1)
        everything_at = self.everything_at
        if horizontal is None:
            before = tuple(self.written_at.get(row, everything_at) for row in region)

        # Every row of the region takes new content, whether it comes
        # from another row or is empty. A scroll is the commonest thing
        # a program does, so this is one call for the whole region
        # rather than one per row. It comes before the move, so that a
        # helper the move calls counts on top of a number that is
        # already written back. Lillecarl/pyterm#128.
        self.touch_rows(row + line_offset for row in rows)

        for row in rows:
            origin = row + source
            inside = top <= origin <= bottom

            if horizontal is None:
                if inside:
                    data_buffer[row + line_offset] = data_buffer[origin + line_offset]
                else:
                    self._erase_row(row + line_offset)
            elif inside:
                self._copy_columns(
                    data_buffer[origin + line_offset],
                    data_buffer[row + line_offset],
                    horizontal,
                )
            else:
                self._erase_columns(data_buffer[row + line_offset], horizontal)

        if horizontal is None:
            # A row that follows a blank row does not continue it.
            #
            # The move brings blank rows into the region: at the top of
            # it for a scroll down, and at the bottom for a scroll up.
            # The row under them still carries the mark it had, and
            # that mark describes a line the move has taken away. A
            # reflow then reads the blank row and the rows under it as
            # one line, and the blank line disappears into the next
            # one. Lillecarl/pyterm#181.
            #
            # `erase_in_display` says the same thing about the row
            # under the range it erases, and cites libvterm and xterm
            # for it. Lillecarl/pyterm#144.
            #
            under_the_blanks = top + steps if amount < 0 else bottom + 1
            self._forget_the_wrap_marks([under_the_blanks + line_offset])

            # And the row the move brings to the top of the region,
            # whose own predecessor the move discarded.
            #
            # A scroll up drops the rows that leave, so the row that
            # lands at the top continues a row that is gone. What is
            # above it is either a line the program wrote separately,
            # outside the region, or the history, and the mark says
            # this row carries on from it.
            #
            # **xterm keeps the mark, and that costs xterm nothing.**
            # `ScrnDeleteLine` moves the `LineData` pointers and clears
            # nothing, and xterm never lays a screen out again. We do,
            # and `Page.unwrap` reads the mark, so keeping it joins two
            # lines a program wrote apart.
            #
            # kitty, WezTerm and Alacritty keep them apart; libvterm
            # and xterm.js join them. The vote is in
            # `ptterm/tests/test_a_scroll_and_the_wrap_mark.py`, which
            # is where a resize can see the mark at all.
            # Lillecarl/pyterm#190.
            if amount > 0:
                self._forget_the_wrap_marks([top + line_offset])

            # Graphics placements scroll with the text. An image sits on
            # whole lines, so it moves only when whole lines move.
            self.graphics.scroll(top + line_offset, bottom + line_offset, amount)
            self.text_sizes.scroll(top + line_offset, bottom + line_offset, amount)

            # Whole lines moved, so readers can move with them: the
            # region in buffer rows, the signed distance (up positive),
            # the counts of its rows before and after, so a reader
            # moves only what still shows its row, and the sequence, so
            # a reader that missed any rebuilds everything instead.
            after = tuple(self.written_at.get(row, everything_at) for row in region)
            self.scroll_seq += 1
            self.scrolls.append(
                LoggedScroll(
                    top + line_offset,
                    bottom + line_offset,
                    steps if amount > 0 else -steps,
                    RegionCounts(before, after),
                    self.scroll_seq,
                )
            )
            del self.scrolls[:-32]

            # The continuation mark moves with the line, because the
            # line carries it. A rectangle carries cells and not lines,
            # so a left or a right margin leaves it alone: the loop
            # above copies columns then, and the rows themselves stay
            # where they are.

    def _copy_columns(self, source, target, horizontal: HorizontalMargins) -> None:
        "Copy the cells between the margins from one row to another."
        left, right = horizontal
        for column in range(left, right + 1):
            cell = source.get(column)
            if cell is None:
                target.pop(column, None)
            else:
                target[column] = cell

    def _erase_columns(self, row, horizontal: HorizontalMargins) -> None:
        """
        Make the cells between the margins empty.

        They take the background that is set now, the same way an
        erased cell does.
        """
        left, right = horizontal
        appearance = self.erase_appearance()

        if appearance:
            blank = _ERASED_CACHE[" ", appearance]
            for column in range(left, right + 1):
                row[column] = blank
        else:
            for column in range(left, right + 1):
                row.pop(column, None)

    def _remove_old_lines_from_history(self) -> None:
        """
        Remove top from the scroll buffer. (Outside bounds of history limit.)

        **The alternate screen keeps nothing above itself.** A
        full-screen program draws on a screen of its own, and what
        scrolls off the top of it is gone: no scrollback reaches it,
        and taking the first screen back gives that one's history. So
        a row under `line_offset` is a row nobody can read.

        They were kept to `history-limit`, which is the depth a person
        chose for the scrollback of their shell. Copy mode is where
        that showed: it reads from the lowest row of the buffer to the
        highest, so the history it offered was taller than the screen
        a program drew. Lillecarl/pyterm#134.
        """
        if self.in_alternate_screen:
            remove_above = self.line_offset
        else:
            remove_above = max(0, self.pt_cursor_position.y - self.get_history_limit())
        data_buffer = self.page.data_buffer
        for line in range(self.history_floor, remove_above):
            data_buffer.pop(line, None)
            self._forget(line)
        self.history_floor = max(self.history_floor, remove_above)
        self.graphics.prune_above(remove_above)
        self.text_sizes.prune_above(remove_above)

    def _forget(self, row: int) -> None:
        """
        Drop the count of a row that has left the history for good.

        This is the one thing about a row that the row does not carry,
        and it is outside on purpose: the *reader* owns it, and a pure
        screen may not track its readers. Lillecarl/pyterm#128. Whether a
        wrap brought the row into being rides on the row itself, so
        dropping the row drops that.

        The count is taken away rather than moved on, so `written_at`
        stays as big as the history and not as big as the session.
        **Nothing draws a row that left the history**, so it needs no
        count to say that it went: it is under `history_floor`, and a
        reader asks for the rows the buffer holds. A pane draws the rows
        of the screen, and copy mode draws from the lowest row of the
        buffer to the highest.
        """
        self.written_at.pop(row, None)

    def clear_history(self) -> None:
        """
        Delete all history from the scroll buffer.
        """
        data_buffer = self.data_buffer
        for line in range(self.history_floor, self.line_offset):
            data_buffer.pop(line, None)
            self._forget(line)
        self.history_floor = max(self.history_floor, self.line_offset)

    def reverse_index(self) -> None:
        top, bottom = self.margins or Margins(0, self.lines - 1)

        if self.pt_cursor_position.y - self.line_offset != top:
            self.cursor_up()
        elif self._cursor_is_between_the_left_and_right_margins():
            self._move_rows(top, bottom, -1)
        # Outside the columns of the region the cursor stays where it
        # is, and nothing scrolls.

    def linefeed(self) -> None:
        """Performs an index and, if `AnsiMode.LINE_FEED_NEW_LINE` is
        set, a carriage return.
        """
        self.index()

        if AnsiMode.LINE_FEED_NEW_LINE in self.mode:
            self.carriage_return()

    def next_line(self) -> None:
        """When `EscE` has been received. Go to the next line, even when LNM has
        not been set."""
        self.index()
        self.carriage_return()
        self.ensure_bounds()

    # ------------------------------------------------------------------
    # The tab stops.
    #
    # `set_tab_stop` and `clear_tab_stop` are further down, with the
    # other settings a program picks with one number.

    def tab(self) -> None:
        """Move to the next tab stop, or to the last column when no stop
        is left on the line.

        The tab stops do not know how wide the screen is, so a stop can
        sit past the last column. The last column stops the cursor: a
        tab never moves it off the line.

        A cursor that already sits past the last column waits to wrap.
        A tab leaves that wait alone, so the next character starts the
        line below. Every other cursor move ends the wait. This one
        does not. kitty, WezTerm, Alacritty and libvterm all agree.

        Private mode 41 is the one exception. `more` drew to the end of
        a row and then wrote a tab, and the tab went nowhere; xterm
        added the mode so that the tab wraps first. It is off unless a
        program asks for it.
        """
        cursor_position = self.pt_cursor_position
        if self.pending_wrap:
            if PrivateMode.MORE_FIX.flag not in self.mode:
                return
            self.carriage_return()
            self.linefeed()
            cursor_position = self.pt_cursor_position
            # The line above was full and the cursor moved on because
            # of it, which is what the wrap flag records.
            self.set_wrapped(cursor_position.y)

        # With a right margin the tab stops there, and not at the last
        # column. That holds even for a cursor that starts left of the
        # left margin: the DEC terminals stop a tab at the margin, and
        # xterm does the same.
        _left, right = self.left_right
        last = right if cursor_position.x <= right else self.columns - 1
        for stop in sorted(self.tabstops):
            if cursor_position.x < stop:
                column = min(stop, last)
                break
        else:
            column = last

        cursor_position.x = column

    def cursor_to_next_tab(self, count: int | None = None) -> None:
        """
        CHT ("CSI Ps I"): move forward over `count` tab stops.

        pyte has no handler for it. ncurses uses it to reach a column
        without drawing the blanks in between.
        """
        for _ in range(count or 1):
            self.tab()

    def cursor_to_previous_tab(self, count: int | None = None) -> None:
        """
        CBT ("CSI Ps Z"): move back over `count` tab stops.

        The first column stops the cursor, the way the last column
        stops a tab.

        **A tab stop move leaves the wait to wrap alone**, which is
        what `tab` does for the same reason: every other cursor move
        ends the wait, and these two do not. So the cursor really does
        go back a tab stop -- a `CSI D` from there lands one column
        left of it -- and the next character wraps anyway. xterm reads
        it this way, and Alacritty, Ghostty and xterm.js draw the same
        screen. Lillecarl/pyterm#108.

        Nothing here clears the flag, which is the whole of it: this is
        one of the two moves that never reach `ensure_bounds`.
        """
        for _ in range(count or 1):
            for stop in sorted(self.tabstops, reverse=True):
                if stop < self.pt_cursor_position.x:
                    column = stop
                    break
            else:
                column = 0
            self.pt_cursor_position.x = column

    def repeat_last_character(self, count: int | None = None) -> None:
        """
        REP ("CSI Pn b"): draw the last character again, `count` times.

        It saves a program the bytes of a run of one character, which
        is what a box or a rule is made of.

        The repeat goes through `draw`, so it wraps at the right
        margin and scrolls at the bottom one exactly the way the
        typing would have. ECMA-48 says nothing about margins; xterm
        reads it this way to match the rest of the terminal, and
        esctest2 asks for it.

        A repeat before anything is drawn draws nothing. There is no
        character to repeat, and a space would be a guess.
        """
        if self.last_character:
            self.draw(self.last_character * (count or 1))

    # ------------------------------------------------------------------
    # Going back over what was typed.
    #
    # A backspace in the first column can reach the row above, and two
    # modes say when. It undoes the typing, so it reads the wrap mark.

    def backspace(self) -> None:
        """
        Move the cursor one column left.

        In the first column it normally stays where it is. Two private
        modes send it to the end of the line above instead, which lets
        a program rub out a line it wrapped:

        - "?45" goes back only when the line was reached by wrapping.
          A backspace then undoes what the typing did, and stops where
          the typing began.
        - "?1045" goes back from any line, and from the first line of
          the region to the last. xterm did this under "?45" until it
          split the two apart in 2023.

        Both need DECAWM. A terminal that does not wrap forward has
        nothing to unwrap.
        """
        # A cursor that waits to wrap sits one column past the last one
        # it wrote, so leaving the wait is itself a move left. With a
        # reverse wrap mode on, that move is the whole backspace and
        # the cursor stays on the character it wrote. Without one the
        # backspace goes on to the character before it.
        #
        # xterm asks for both: `test_BS_CursorStartsInDoWrapPosition`
        # writes "ab", backspaces and writes "X" for "Xb", and
        # `test_BS_ReverseWrapStartingInDoWrapPosition` does the same
        # with the mode on for "aX".
        if self.pending_wrap:
            self._leave_the_pending_wrap()
            if self._reverse_wrap_mode() is not None:
                return

        self.cursor_back()

    def _reverse_wrap_mode(self) -> PrivateMode | None:
        """
        The reverse wrap mode that is on, or `None` when neither is.

        Both need DECAWM: a terminal that does not wrap forward has
        nothing to unwrap. The wider mode wins when both are set.
        """
        if PrivateMode.AUTOWRAP.flag not in self.mode:
            return None
        if PrivateMode.REVERSE_WRAP_ANYWHERE.flag in self.mode:
            return PrivateMode.REVERSE_WRAP_ANYWHERE
        if PrivateMode.REVERSE_WRAP.flag in self.mode:
            return PrivateMode.REVERSE_WRAP
        return None

    def _backspace_wraps(self) -> bool:
        """
        Send the cursor to the end of the line above, and say whether
        it went.

        The line above ends at the right margin, because that is where
        the wrap that put the cursor here came from.
        """
        mode = self._reverse_wrap_mode()
        if mode is None:
            return False
        anywhere = mode is PrivateMode.REVERSE_WRAP_ANYWHERE

        cursor_position = self.pt_cursor_position
        left, right = self.left_right
        # The left edge counts as well as the margin. A cursor placed
        # left of the margin has nowhere to go but the line above.
        if cursor_position.x > left and cursor_position.x != 0:
            return False

        top, bottom = self.margins or Margins(0, self.lines - 1)
        row = cursor_position.y - self.line_offset
        if row > top:
            if not anywhere and not self.is_wrapped(cursor_position.y):
                return False  # The typing did not reach this line by wrapping.
            cursor_position.y -= 1
        elif anywhere:
            # From the top of the region back to the bottom of it.
            cursor_position.y = bottom + self.line_offset
        else:
            return False

        cursor_position.x = right
        self.pending_wrap = False
        return True

    # ------------------------------------------------------------------
    # Saving the cursor and bringing it back.
    #
    # A savepoint holds more than a position: the rendition, the
    # charsets, origin mode and the protection marks travel with it.

    def save_cursor(self) -> None:
        """
        Remember the cursor, so that a restore can bring it back.

        A terminal remembers one cursor, not a stack of them: a second
        save replaces the first, and a restore leaves what it read in
        place, so two restores in a row give the same answer. kitty and
        xterm both work that way.
        """
        self.savepoints[:] = [
            _Savepoint(
                self.pt_cursor_position.x,
                # The row within the screen, not within the buffer. A
                # save remembers a place on the screen, so a scroll
                # between the save and the restore must not drag the
                # cursor back into the history.
                self.pt_cursor_position.y - self.line_offset,
                # A copy: the list on the screen is written in place
                # when a program designates a set, and a savepoint that
                # shared it would change under the restore.
                list(self.g_charsets),
                self.gl,
                PrivateMode.ORIGIN.flag in self.mode,
                # DECAWM is not here. xterm does not bring the wrap
                # back on a restore, and its own suite asks for that:
                # a save with the wrap on, a reset, and a restore
                # leaves the wrap off.
                # The rendition alone. A hyperlink is not part of the
                # cursor that "ESC 7" remembers.
                self._rendition,
                self.protection,
                # A character in the last column leaves the cursor
                # waiting to wrap, and the wait is where the cursor is
                # rather than a thing beside it. Without this a save
                # and a restore with nothing between them moved the
                # next character a row up. xterm, Alacritty, Ghostty
                # and WezTerm all bring it back. Lillecarl/pyterm#90.
                self.pending_wrap,
            )
        ]

    def restore_cursor(self) -> None:
        """
        Bring back the cursor that a save remembered.

        The saved cursor stays, so a second restore gives the same
        answer as the first.
        """
        if self.savepoints:
            savepoint = self.savepoints[-1]

            self.g_charsets = list(savepoint.g_charsets)
            self.gl = savepoint.gl
            self._rendition = savepoint.rendition
            self.protection = savepoint.protection
            self._rebuild_appearance()

            # Origin mode is part of the cursor, so it comes back the
            # way it was saved. Both ways: a save with the mode off
            # takes the mode off again.
            if savepoint.origin:
                self.set_mode(PrivateMode.ORIGIN.flag)
            else:
                self.reset_mode(PrivateMode.ORIGIN.flag)

            # `line_offset` follows the cursor, so read it before the
            # cursor moves.
            line_offset = self.line_offset

            self.pt_cursor_position.x = savepoint.cursor_x
            self.pt_cursor_position.y = savepoint.cursor_y + line_offset
            # Only the screen bounds hold the cursor here. A restore
            # brings back the place that was saved, which may sit
            # outside the margins that are set now: "CSI r" homes the
            # cursor, so a save from before it is usually above the top
            # margin. kitty and xterm both keep it there.
            self.ensure_bounds()

            # And then the wait, because `ensure_bounds` ends one: it
            # is the one place that says a move of the cursor ends the
            # wait, and a restore is not a move. The column comes back
            # with it, since a cursor that waits sits one past the last
            # column and the bounds folded it in.
            # Lillecarl/pyterm#90.
            if savepoint.pending_wrap:
                self.pt_cursor_position.x = savepoint.cursor_x
                self.pending_wrap = True
        else:
            # Nothing was saved, so the restore brings back the state
            # that a terminal starts with: the home position, no origin
            # mode and the character sets of the start. kitty does the
            # same. :todo: DECAWM?
            self.reset_mode(PrivateMode.ORIGIN.flag)
            self.g_charsets = [cs.LAT1_MAP] * 4
            self.gl = 0
            self.cursor_position()

    def _erase_row(self, row: int) -> None:
        """
        Make the absolute row `row` an empty row.

        A row takes the background that is set now, the same way an
        erased cell does. Without a background the row can go away,
        which keeps the screen sparse.
        """
        data_buffer = self.data_buffer
        appearance = self.erase_appearance()
        self.touch(row)

        if appearance is None:
            data_buffer.pop(row, None)
            return

        # A fresh row, so the continuation mark of whatever stood here
        # goes with the cells.
        line = page_module.Row()
        erased = _ERASED_CACHE[" ", appearance]
        for column in range(self.columns):
            line[column] = erased
        data_buffer[row] = line

    # ------------------------------------------------------------------
    # Inserting and deleting rows and columns.
    #
    # Each one moves what is there and leaves blanks behind. A margin
    # bounds every one of them, and what falls outside is gone.

    def insert_lines(self, count: int | None = None) -> None:
        """Inserts the indicated # of lines at line with cursor. Lines
        displayed **at** and below the cursor move down. Lines moved
        past the bottom margin are lost.

        :param count: number of lines to delete.
        """
        count = count or 1
        top, bottom = self.margins or Margins(0, self.lines - 1)
        first = self.pt_cursor_position.y - self.line_offset

        # The cursor has to stand inside the region, in both the rows
        # and the columns of it. Outside it, IL does nothing.
        if not top <= first <= bottom:
            return
        if not self._cursor_is_between_the_left_and_right_margins():
            return

        self._move_rows(first, bottom, -count)
        self.carriage_return()

    def delete_lines(self, count: int | None = None) -> None:
        """Deletes the indicated # of lines, starting at line with
        cursor. As lines are deleted, lines displayed below cursor
        move up. Lines added to bottom of screen have spaces with same
        character attributes as last line moved up.

        :param int count: number of lines to delete.
        """
        count = count or 1
        top, bottom = self.margins or Margins(0, self.lines - 1)
        first = self.pt_cursor_position.y - self.line_offset

        # The cursor has to stand inside the region, in both the rows
        # and the columns of it. Outside it, DL does nothing.
        if not top <= first <= bottom:
            return
        if not self._cursor_is_between_the_left_and_right_margins():
            return

        self._move_rows(first, bottom, count)

        # DL moves the cursor to the first column, the same way IL does.
        self.carriage_return()

    def insert_characters(self, count: int | None = None) -> None:
        """Inserts the indicated # of blank characters at the cursor
        position. The cursor does not move and remains at the beginning
        of the inserted blank characters. Data on the line is shifted
        forward.

        :param int count: number of characters to insert.

        A right margin is the edge of the line, and the cells after it
        stay where they are. From outside the margins ICH does nothing.
        """
        count = count or 1
        cursor_x = self.pt_cursor_position.x
        left, right = self.left_right
        if not left <= cursor_x <= right:
            return

        edge = right + 1
        line = self.data_buffer[self.pt_cursor_position.y]
        self.touch(self.pt_cursor_position.y)

        if self.text_sizes.blocks:
            self.text_sizes.shift(self, self.pt_cursor_position.y, cursor_x, count, edge)

        # Move what sits at and after the cursor to the right. What
        # falls off the right edge is lost.
        moved = {}
        for column in list(line.keys()):
            if column < cursor_x or column > right:
                continue
            cell = line.pop(column)
            if column + count < edge:
                moved[column + count] = cell
        line.update(moved)

        appearance = self.erase_appearance()
        if appearance:
            blank = _ERASED_CACHE[" ", appearance]
            for column in range(cursor_x, min(cursor_x + count, edge)):
                line[column] = blank

        # The cursor and the right edge are where a double width
        # character can lose half of itself.
        self.repair_wide_char(line, cursor_x)
        self.repair_wide_char(line, edge)

    def delete_characters(self, count: int | None = None) -> None:
        """
        DCH ("CSI Ps P"): delete characters at the cursor.

        A right margin is the edge of the line, and the cells after it
        stay where they are. From outside the margins DCH does nothing.
        """
        count = count or 1
        cursor_x = self.pt_cursor_position.x
        left, right = self.left_right
        if not left <= cursor_x <= right:
            return

        edge = right + 1
        line = self.data_buffer[self.pt_cursor_position.y]
        self.touch(self.pt_cursor_position.y)

        if self.text_sizes.blocks:
            self.text_sizes.shift(self, self.pt_cursor_position.y, cursor_x, -count, edge)

        # Move what sits after the deleted characters to the left.
        moved = {}
        for column in list(line.keys()):
            if column < cursor_x or column > right:
                continue
            cell = line.pop(column)
            if column - count >= cursor_x:
                moved[column - count] = cell
        line.update(moved)

        appearance = self.erase_appearance()
        if appearance:
            blank = _ERASED_CACHE[" ", appearance]
            for column in range(max(cursor_x, edge - count), edge):
                line[column] = blank

        self.repair_wide_char(line, cursor_x)
        self.repair_wide_char(line, max(cursor_x, edge - count))

    # ------------------------------------------------------------------
    # Placing the cursor.
    #
    # Origin mode decides what a number counts from, so every one of
    # these ends at `ensure_bounds`.

    def cursor_position(
        self,
        line: int | None = None,
        column: int | None = None,
        private: object = False,
    ) -> None:
        """Set the cursor to a specific `line` and `column`.

        A private marker makes another sequence, and it is not HVP.
        "CSI > Pp ; Pv f" is XTFMTKEYS, which says which form a key
        with a modifier goes out in. Reading that as a position moved
        the cursor to row four, and every character the program drew
        after it landed in the wrong place. Lillecarl/pyterm#185.

        In origin mode the region is the whole page that a program
        sees. A row past the bottom of it holds at the bottom, the way
        a column past the right margin holds at the margin, and the way
        a row past the last row of the screen holds there without the
        mode. The move still happens: the column is set either way.

        pyte leaves the cursor where it stands instead. The whole
        panel moves it, and so does xterm.

        :param int line: line number to move the cursor to.
        :param int column: column number to move the cursor to.
        """
        if private == ">":
            self.set_key_format_options(line, column)
            return
        if private:
            return

        column = (column or 1) - 1
        line = (line or 1) - 1

        # If origin mode (DECOM) is set, line number are relative to
        # the top scrolling margin.
        margins = self.margins

        if margins is not None and PrivateMode.ORIGIN.flag in self.mode:
            line = min(line + margins.top, margins.bottom)

        column = self._column_in_origin_mode(column)

        self.pt_cursor_position.x = column
        self.pt_cursor_position.y = line + self.line_offset
        self.ensure_bounds()

    def _column_in_origin_mode(self, column: int) -> int:
        """
        Read a column that a program counted from the left margin.

        In origin mode the region is the whole page that a program
        sees, so column one is the left margin and the right margin
        holds the cursor. Without the mode, or without margins, the
        column is the column of the screen.
        """
        margins = self.horizontal_margins
        if margins is None or PrivateMode.ORIGIN.flag not in self.mode:
            return column
        return min(column + margins.left, margins.right)

    def cursor_to_column(self, column: int | None = None) -> None:
        """
        CHA ("CSI Ps G"): move to a column of the current line.

        The column is counted from the left margin in origin mode.

        :param int column: column number to move the cursor to.
        """
        self.pt_cursor_position.x = self._column_in_origin_mode((column or 1) - 1)
        self.ensure_bounds()

    def cursor_to_absolute_column(self, column: int | None = None) -> None:
        """
        HPA ("CSI Ps `"): move to a column of the line.

        DEC gives HPA the column of the screen and CHA the column of
        the region, so origin mode would move one and not the other.
        xterm moves both, and a program that asks where the cursor
        landed is told the same way, so the two have to agree: a
        report in origin mode counts from the margin, and a move that
        did not would answer a column the program never asked for.

        `reported_position` is the other half of this.

        :param int column: column number to move the cursor to.
        """
        self.cursor_to_column(column)

    def cursor_to_line(self, line: int | None = None) -> None:
        """Moves cursor to a specific line in the current column.

        :param int line: line number to move the cursor to.
        """
        self.pt_cursor_position.y = (line or 1) - 1 + self.line_offset

        # If origin mode (DECOM) is set, line number are relative to
        # the top scrolling margin.
        margins = self.margins

        if PrivateMode.ORIGIN.flag in self.mode and margins is not None:
            self.pt_cursor_position.y += margins.top

            # FIXME: should we also restrict the cursor to the scrolling
            # region?

        self.ensure_bounds()

    def bell(self, *args) -> None:
        "Bell"
        self.bell_func()

    def cursor_down(self, count: int | None = None) -> None:
        """Moves cursor down the indicated # of lines in same column.
        Cursor stops at bottom margin.

        :param int count: number of lines to skip.
        """
        self._leave_the_pending_wrap()

        cursor_position = self.pt_cursor_position
        margins = self.margins or Margins(0, self.lines - 1)

        # Ensure bounds.
        # (Following code is faster than calling `self.ensure_bounds`.)
        top, bottom = margins
        row = cursor_position.y - self.line_offset
        # Outside the region the bottom of the screen stops the
        # cursor, not the margin. Below the region the margin would
        # move the cursor up, which a move down never does. Above
        # the region it would stop the cursor too early.
        limit = self.lines - 1 if row < top or row > bottom else bottom
        cursor_position.y = min(cursor_position.y + (count or 1), limit + self.line_offset)

        self.max_y = max(self.max_y, cursor_position.y)

    def cursor_down1(self, count: int | None = None) -> None:
        """Moves cursor down the indicated # of lines to column 1.
        Cursor stops at bottom margin.

        :param int count: number of lines to skip.
        """
        self.cursor_down(count)
        self.carriage_return()

    def cursor_up(self, count: int | None = None) -> None:
        """Moves cursor up the indicated # of lines in same column.
        Cursor stops at top margin.

        :param int count: number of lines to skip.
        """
        top, bottom = self.margins or Margins(0, self.lines - 1)
        row = self.pt_cursor_position.y - self.line_offset
        outside_the_region = row < top or row > bottom

        self.pt_cursor_position.y -= count or 1

        # Outside the region the top of the screen stops the cursor,
        # not the margin. Above the region the margin would move the
        # cursor down, and below it the margin would stop it too early.
        self.ensure_bounds(use_margins=not outside_the_region)

    def cursor_up1(self, count: int | None = None) -> None:
        """Moves cursor up the indicated # of lines to column 1. Cursor
        stops at bottom margin.

        :param int count: number of lines to skip.
        """
        self.cursor_up(count)
        self.carriage_return()

    def cursor_back(self, count: int | None = None) -> None:
        """Moves cursor left the indicated # of columns. Cursor stops
        at left margin.

        :param int count: number of columns to skip.

        The left margin stops the cursor, but only when the cursor
        starts at or right of it. Left of the margin the first column
        stops it, because the margin would move the cursor right, and
        a move left never does that.

        With a reverse wrap mode on, the first column does not stop it
        either: the cursor carries on at the end of the line above,
        one column at a time. `backspace` says what the two modes do.
        """
        count = count or 1

        # A cursor that waits to wrap is not folded back first. xterm
        # does fold: a "CSI D" after the wait lands two columns left of
        # where the wait sat. Every judge of the panel lands one column
        # left, which is what falls out of `ensure_bounds`, and a panel
        # that agrees against xterm alone is the panel's to win.
        # Lillecarl/pyterm#108.
        if self._reverse_wrap_mode() is not None:
            self._walk_back(count)
            return

        cursor_position = self.pt_cursor_position
        left, _right = self.left_right
        if cursor_position.x < left:
            left = 0

        cursor_position.x = max(left, cursor_position.x - count)
        self.ensure_bounds()

    def _walk_back(self, count: int) -> None:
        """
        Move `count` columns left, over the end of a line where a
        reverse wrap mode allows it.

        This walks a column at a time, because each step may leave the
        line. A program may ask for more steps than the screen holds,
        so the count is cut down first: the wider mode brings the
        cursor round to the same place every full turn of the region,
        and the narrower one has stopped long before.
        """
        top, bottom = self.margins or Margins(0, self.lines - 1)
        left, right = self.left_right
        turn = (bottom - top + 1) * (right - left + 1)
        if count > 2 * turn:
            count = turn + count % turn

        cursor_position = self.pt_cursor_position
        for _step in range(count):
            # Left of the margin the first column is the limit, the
            # way it is for a move that does not wrap.
            limit = left if cursor_position.x >= left else 0
            if cursor_position.x > limit:
                cursor_position.x -= 1
            elif not self._backspace_wraps():
                break
        self.ensure_bounds()

    def cursor_forward(self, count: int | None = None) -> None:
        """Moves cursor right the indicated # of columns. Cursor stops
        at right margin.

        :param int count: number of columns to skip.

        The right margin stops the cursor, but only when the cursor
        starts at or left of it. Right of the margin the last column
        stops it.
        """
        cursor_position = self.pt_cursor_position
        _left, right = self.left_right
        if cursor_position.x > right:
            right = self.columns - 1

        cursor_position.x = min(right, cursor_position.x + (count or 1))
        self.ensure_bounds()

    # ------------------------------------------------------------------
    # Erasing.
    #
    # An erased cell takes the background that is set now, and it is an
    # `ErasedCell`: a combining mark falls off one and hangs on a space
    # that a program wrote. Lillecarl/pyterm#58.

    def erase_appearance(self) -> Appearance | None:
        "How an erased cell is drawn now: `sgr.erased_appearance` of the rendition."
        return erased_appearance(self._rendition)

    def erase_characters(self, count: int | None = None) -> None:
        """Erases the indicated # of characters, starting with the
        character at cursor position. Character attributes are set
        cursor attributes. The cursor remains in the same position.

        :param int count: number of characters to erase.

        .. warning::

           Even though *ALL* of the VTXXX manuals state that character
           attributes **should be reset to defaults**, ``libvte``,
           ``xterm`` and ``ROTE`` completely ignore this. Same applies
           too all ``erase_*()`` and ``delete_*()`` methods.
        """
        count = count or 1
        cursor_position = self.pt_cursor_position
        row = self.data_buffer[cursor_position.y]
        self.touch(cursor_position.y)
        # ECH writes a cell even when nothing paints it: the erase has
        # to take the content away whether or not it has a colour.
        erased = _ERASED_CACHE[" ", self.erase_appearance() or PLAIN_APPEARANCE]

        end = min(cursor_position.x + count, self.columns)
        if self.text_sizes.blocks:
            self.text_sizes.cover(self, cursor_position.y, cursor_position.y, cursor_position.x, end)
        for column in range(cursor_position.x, end):
            # ECH leaves a cell that SPA marked alone.
            cell = row.get(column)
            if cell is not None and self._erase_holds(cell, False):
                continue
            row[column] = erased

        self.repair_wide_char(row, cursor_position.x)
        self.repair_wide_char(row, end)
        if self.graphics.placements:
            self.graphics.cover(cursor_position.y, cursor_position.y, cursor_position.x, end)

    def _move_columns(self, top: int, bottom: int, left: int, right: int, amount: int) -> None:
        """
        Move the cells between `left` and `right` by `amount` columns.

        Every row from `top` to `bottom` moves, so this carries a
        rectangle. A positive amount moves the cells right, which is
        what DECIC asks for. The cells that come in are empty, and the
        ones that go past a margin are dropped.
        """
        steps = min(abs(amount), right - left + 1)
        if steps == 0:
            return

        if amount > 0:
            columns = range(right, left - 1, -1)
            source = -steps
        else:
            columns = range(left, right + 1)
            source = steps

        line_offset = self.line_offset
        data_buffer = self.data_buffer
        appearance = self.erase_appearance()
        blank = _ERASED_CACHE[" ", appearance] if appearance else None

        for row in range(top, bottom + 1):
            line = data_buffer[row + line_offset]
            self.touch(row + line_offset)
            for column in columns:
                origin = column + source
                cell = line.get(origin) if left <= origin <= right else None
                if cell is not None:
                    line[column] = cell
                elif blank is None:
                    line.pop(column, None)
                else:
                    line[column] = blank

            # Both edges are where a double width character can lose
            # half of itself.
            self.repair_wide_char(line, left)
            self.repair_wide_char(line, right + 1)

    def _region_holds_the_cursor(self) -> bool:
        "True when the cursor stands inside the scrolling region."
        top, bottom = self.margins or Margins(0, self.lines - 1)
        row = self.pt_cursor_position.y - self.line_offset
        if not top <= row <= bottom:
            return False
        return self._cursor_is_between_the_left_and_right_margins()

    def insert_columns(self, count: int | None = None) -> None:
        """
        DECIC ("CSI Pn ' }"): insert columns at the cursor.

        Every row of the scrolling region moves, and not the row of the
        cursor alone. The cells that go past the right margin are lost.
        From outside the region DECIC does nothing.
        """
        if not self._region_holds_the_cursor():
            return

        top, bottom = self.margins or Margins(0, self.lines - 1)
        _left, right = self.left_right
        self._move_columns(top, bottom, self.pt_cursor_position.x, right, count or 1)

    def delete_columns(self, count: int | None = None) -> None:
        """
        DECDC ("CSI Pn ' ~"): delete columns at the cursor.

        Every row of the scrolling region moves, the way DECIC moves
        them. From outside the region DECDC does nothing.
        """
        if not self._region_holds_the_cursor():
            return

        top, bottom = self.margins or Margins(0, self.lines - 1)
        _left, right = self.left_right
        self._move_columns(top, bottom, self.pt_cursor_position.x, right, -(count or 1))

    def forward_index(self) -> None:
        """
        DECFI ("ESC 9"): move the cursor one column to the right.

        At the right margin the cursor stays, and the region moves one
        column to the left instead. Right of the margin the cursor
        moves on its own until the edge of the screen stops it.

        A cursor that waits to wrap past the last column stands on the
        last column, so it moves the region as well.
        """
        cursor_position = self.pt_cursor_position
        _left, right = self.left_right
        # A cursor that waits to wrap stands on the column before it.
        column = cursor_position.x - 1 if self.pending_wrap else min(cursor_position.x, self.columns - 1)

        if column == right:
            top, bottom = self.margins or Margins(0, self.lines - 1)
            self._move_columns(top, bottom, *self.left_right, -1)
        elif column < self.columns - 1:
            cursor_position.x = column + 1
        self.pending_wrap = False

    def back_index(self) -> None:
        """
        DECBI ("ESC 6"): move the cursor one column to the left.

        At the left margin the cursor stays, and the region moves one
        column to the right instead. Left of the margin the cursor
        moves on its own until the first column stops it.
        """
        cursor_position = self.pt_cursor_position
        left, _right = self.left_right

        if cursor_position.x == left:
            top, bottom = self.margins or Margins(0, self.lines - 1)
            self._move_columns(top, bottom, *self.left_right, 1)
        elif cursor_position.x > 0:
            cursor_position.x -= 1
        self.pending_wrap = False

    def erase_in_line(self, type_of: int = 0, private: bool = False) -> None:
        """Erases a line in a specific way.

        :param int type_of: defines the way the line should be erased in:

            * ``0`` -- Erases from cursor to end of line, including cursor
              position.
            * ``1`` -- Erases from beginning of line to cursor,
              including cursor position.
            * ``2`` -- Erases complete line.
        :param bool private: ``True`` for DECSEL ("CSI ? Ps K"), the
                             selective erase. It leaves a cell that
                             DECSCA marked alone; EL does not.
        """
        data_buffer = self.data_buffer
        pt_cursor_position = self.pt_cursor_position
        appearance = self.erase_appearance()

        if type_of == 0:
            columns = range(pt_cursor_position.x, self.columns)
        elif type_of == 1:
            columns = range(pt_cursor_position.x + 1)
        else:
            columns = range(self.columns)

        line = data_buffer[pt_cursor_position.y]
        self.touch(pt_cursor_position.y)
        if self.graphics.placements:
            self.graphics.cover(pt_cursor_position.y, pt_cursor_position.y, columns.start, columns.stop)
        if self.text_sizes.blocks:
            self.text_sizes.cover(self, pt_cursor_position.y, pt_cursor_position.y, columns.start, columns.stop)
        holds = self._erase_holds
        erased = _ERASED_CACHE[" ", appearance] if appearance else None

        for column in columns:
            cell = line.get(column)
            if cell is not None and holds(cell, private is True):
                continue
            if erased is None:
                line.pop(column, None)
            else:
                line[column] = erased

        self._end_the_wrap_out_of_this_line(columns)

        if erased is None and not line:
            # The line holds nothing, so it can go away and keep the
            # screen sparse.
            data_buffer.pop(pt_cursor_position.y, None)
            return

        self._repair_erased_line(line, columns)

    def _end_the_wrap_out_of_this_line(self, columns: range) -> None:
        """
        An erase that clears the end of a line ends the wrap out of it.

        A line that a wrap started carries a mark saying it continues
        the line above, and a resize joins the two again. Once the text
        that wrapped away is erased, nothing wrapped out of this line,
        so the mark on the line below goes as well.

        An erase that stops before the last column leaves the mark: text
        is still there to have wrapped.

        libvterm asks for this in `32state_flow.test`, and it is the
        only thing that can: no judge on the panel reports the mark, and
        it is visible only through a resize.
        """
        if columns.stop < self.columns:
            return
        below = self.pt_cursor_position.y + 1
        self.set_wrapped(below, False)

    def _repair_erased_line(self, line, columns: range) -> None:
        "Repair the two ends of a range of cells that an erase took away."
        self.repair_wide_char(line, columns.start)
        self.repair_wide_char(line, columns.stop)

    def _move_the_screen_into_history(self) -> bool:
        """
        Slide the screen down the buffer past its last row that holds
        anything, so those rows become history. Whether any moved.

        kitty's `screen_move_into_scrollback`: only the first screen,
        and only with no region, keeps a history to move into.
        """
        whole = self.margins in (None, Margins(0, self.lines - 1))
        if self._original_screen is not None or not whole or self.horizontal_margins is not None:
            return False
        top = self.line_offset
        held = [row for row in range(top, top + self.lines) if self.data_buffer.get(row)]
        if not held:
            return False
        bottom = held[-1] - top
        # The cursor stays on its row of the screen: the slide moves it with the buffer.
        self._slide_the_screen_under_the_region(bottom, bottom + 1)
        return True

    def erase_in_display(self, type_of: int = 0, private: bool = False) -> None:
        """Erases display in a specific way.

        :param int type_of: defines the way the line should be erased in:

            * ``0`` -- Erases from cursor to end of screen, including
              cursor position.
            * ``1`` -- Erases from beginning of screen to cursor,
              including cursor position.
            * ``2`` -- Erases complete display. All lines are erased
              and changed to single-width. Cursor does not move.
            * ``3`` -- Erase saved lines. (Xterm) Clears the history.
            * ``22`` -- kitty's: the screen goes into the history,
              images too, and then ``2``.
        :param bool private: when ``True`` character attributes aren left
                             unchanged **not implemented**.
        """
        if type_of in (EraseExtent.ALL, EraseExtent.HISTORY, EraseExtent.INTO_HISTORY):
            self.extra_cursors.clear()
        if type_of == EraseExtent.INTO_HISTORY:
            if self._move_the_screen_into_history():
                # The images went with their rows. What still reaches
                # the screen goes with the erase, as kitty clears it.
                self.graphics.prune_below(self.line_offset - 1)
                self.text_sizes.prune_below(self.line_offset - 1)
            else:
                self.graphics.remove_all_placements()
            type_of = EraseExtent.ALL
        elif type_of in (2, 3):
            # Clearing the screen (ED 2) or the history (ED 3) removes
            # all graphics placements. (The image data is kept.)
            self.graphics.remove_all_placements()
            if type_of == EraseExtent.HISTORY:
                self.text_sizes.prune_above(self.line_offset)
        if type_of == EraseExtent.ALL:
            self.text_sizes.dec_line = None

        line_offset = self.line_offset
        pt_cursor_position = self.pt_cursor_position
        try:
            max_line = max(self.page.data_buffer)
        except ValueError:
            # max() called on empty sequence: no line holds a cell yet.
            # There is nothing to take away, but a background still has
            # to reach the whole screen.
            max_line = line_offset - 1

        if type_of == 3:
            # "CSI 3 J" takes the history away and leaves the screen
            # as it is. xterm draws it that way, and a program that
            # wants the screen cleared as well sends "CSI 2 J" first.
            self.clear_history()
        else:
            appearance = self.erase_appearance()

            # A line that holds nothing needs no cell, so the erasing
            # stops at the last line in use. A background has to reach
            # the bottom of the screen, though.
            last_line = max(max_line, line_offset + self.lines - 1) if appearance else max_line

            try:
                interval = (
                    # a) erase from cursor to the end of the display, including
                    # the cursor,
                    range(pt_cursor_position.y + 1, last_line + 1),
                    # b) erase from the beginning of the display to the cursor,
                    # including it,
                    range(line_offset, pt_cursor_position.y),
                    # c) erase the whole display.
                    range(line_offset, last_line + 1),
                )[type_of]
            except IndexError:
                return

            data_buffer = self.data_buffer
            erased = _ERASED_CACHE[" ", appearance] if appearance else None

            # "CSI 2 J" takes the whole screen, marks and all. Only
            # the two that erase a part of it read the marks, and the
            # selective erase reads them whatever its parameter is.
            # xterm draws it that way, and its own conformance suite
            # clears the screen with "CSI 2 J" between tests.
            reads_the_marks = self._protected_chars and (private is True or type_of != 2)

            # A row that is erased is no longer the tail of a line that
            # wrapped: the text that wrapped onto it is gone. The note
            # has to go with the text, or it outlives what it
            # describes. A reflow then joins two lines that were never
            # one, and a reverse wrap walks back over a line the
            # typing never reached.
            self._forget_the_wrap_marks(interval)

            # And the row under the range. The last row of the range
            # holds nothing now, so nothing wrapped out of it, and the
            # row below does not continue it. `ED 1` with the cursor on
            # a continuation row is the case: the range stops above the
            # cursor, and the erase of the cursor's own row does not
            # reach the last column, so nothing else says it.
            #
            # libvterm clears the mark there, and xterm clears the flag
            # of every row `ClearBufRows` empties, which is the same
            # statement one row up. Lillecarl/pyterm#144.
            if interval:
                self.set_wrapped(interval.stop, False)

            self.touch_rows(interval)
            if self.graphics.placements:
                # An image reaches rows that hold no cell, which the
                # interval stops above.
                bottom = max(interval.stop, line_offset + self.lines) if type_of == 0 else interval.stop
                self.graphics.cover(interval.start, bottom - 1, 0, self.columns)
            if self.text_sizes.blocks:
                bottom = max(interval.stop, line_offset + self.lines) if type_of == 0 else interval.stop
                self.text_sizes.cover(self, interval.start, bottom - 1, 0, self.columns)

            for line in interval:
                if reads_the_marks:
                    # A cell that carries a mark stays, so the row
                    # cannot go away whole.
                    self._erase_row_in_place(data_buffer[line], erased, private is True)
                    continue

                data_buffer[line] = page_module.Row()
                if erased is not None:
                    # A background is set, so the erased cells take it.
                    row = data_buffer[line]
                    for column in range(self.columns):
                        row[column] = erased

            # In case of 0 or 1 we have to erase the line with the cursor.
            if type_of in [0, 1]:
                self.erase_in_line(type_of, private=private)

    def _erase_row_in_place(self, row, erased, selective: bool) -> None:
        "Erase every cell of a row that carries no mark."
        for column in range(self.columns):
            cell = row.get(column)
            if cell is not None and self._erase_holds(cell, selective):
                continue
            if erased is None:
                row.pop(column, None)
            else:
                row[column] = erased

    # ------------------------------------------------------------------
    # The rectangles: DECFRA, DECERA, DECSERA and DECCRA.
    #
    # Two corners name an area, and DECSACE says whether that is a
    # rectangle or the stream between them.

    def _rectangle(
        self, top: int, left: int, bottom: int, right: int, *, stream: bool = False
    ) -> tuple[int, int, int, int] | None:
        """
        Read the four corners that a rectangle command names.

        A `stream` runs from the first corner to the second, so its
        right corner may lie left of its left one on a later row.

        The numbers count from one. Origin mode counts them from the
        margins, so the corners move with the region and a missing
        corner is a margin. A margin does not hold the rectangle in:
        DECFRA, DECERA, DECSERA and DECCRA all reach the whole screen.

        A corner past the screen stops at the edge. A rectangle that
        ends before it starts is no rectangle, and the answer is None.
        """
        lines, columns = self.lines, self.columns
        in_origin_mode = PrivateMode.ORIGIN.flag in self.mode

        vertical = self.margins
        if in_origin_mode and vertical is not None:
            first_row, last_row = vertical.top, vertical.bottom
        else:
            first_row, last_row = 0, lines - 1

        horizontal = self.horizontal_margins
        if in_origin_mode and horizontal is not None:
            first_column, last_column = horizontal
        else:
            first_column, last_column = 0, columns - 1

        top, left = self._corner(top, left)
        bottom = first_row + bottom - 1 if bottom else last_row
        right = first_column + right - 1 if right else last_column

        # The order is read before the edge of the screen cuts the
        # rectangle down. A rectangle that starts past the screen would
        # otherwise fold onto the last row and fill it.
        if bottom < top or (right < left and (not stream or bottom == top)):
            return None
        if top >= lines or (left >= columns and not stream):
            return None
        left = min(left, columns - 1)

        return top, left, min(bottom, lines - 1), min(right, columns - 1)

    def _corner(self, top: int, left: int) -> tuple[int, int]:
        """
        Read the row and the column of one corner of a rectangle.

        The numbers count from one, and origin mode counts them from
        the margins. Nothing here holds the corner on the screen: the
        caller knows what it wants to do with a corner past the edge.
        """
        row = (top or 1) - 1
        column = (left or 1) - 1

        if PrivateMode.ORIGIN.flag in self.mode:
            vertical = self.margins
            if vertical is not None:
                row += vertical.top
            horizontal = self.horizontal_margins
            if horizontal is not None:
                column += horizontal.left

        return row, column

    #: The characters that DECFRA writes. They are the two ranges of a
    #: Latin-1 terminal, and xterm drops a code outside them.
    FILL_RANGES = ((32, 126), (160, 255))

    def fill_rectangle(self, *params: int, **kwargs) -> None:
        """
        DECFRA ("CSI Pch ; Pt ; Pl ; Pb ; Pr $ x"): fill a rectangle
        with one character.

        Pch is the code of the character. Each cell takes the rendition
        that is set now, the way a drawn cell does, so a fill under
        DECSCA carries the mark of DECSCA.

        The cursor does not move.
        """
        code = _param(params, 0)
        if not any(low <= code <= high for low, high in self.FILL_RANGES):
            return

        corners = self._rectangle(*_four(params, 1))
        if corners is None:
            return
        top, left, bottom, right = corners
        if self.text_sizes.blocks:
            self.text_sizes.cover(self, top + self.line_offset, bottom + self.line_offset, left, right + 1)

        protection = self.protection
        if protection:
            cell = _PROTECTED_CHAR_CACHE[(chr(code), self._appearance, protection)]
            self._protected_chars = True
        else:
            cell = _CHAR_CACHE[(chr(code), self._appearance)]

        data_buffer = self.data_buffer
        line_offset = self.line_offset
        for row in range(top, bottom + 1):
            line = data_buffer[row + line_offset]
            self.touch(row + line_offset)
            for column in range(left, right + 1):
                line[column] = cell
            self.repair_wide_char(line, left)
            self.repair_wide_char(line, right + 1)

    def erase_rectangle(self, *params: int, **kwargs) -> None:
        """
        DECERA ("CSI Pt ; Pl ; Pb ; Pr $ z"): erase a rectangle.

        Each cell takes the background that is set now, the way every
        other erase leaves a cell. No mark holds DECERA away from a
        cell. DECSERA is the one that reads a mark.

        The cursor does not move.
        """
        self._erase_rectangle(self._rectangle(*_four(params, 0)), False)

    def selective_erase_rectangle(self, *params: int, **kwargs) -> None:
        """
        DECSERA ("CSI Pt ; Pl ; Pb ; Pr $ {"): erase a rectangle, and
        leave the cells that DECSCA marked alone.

        Only the mark of DECSCA holds DECSERA away from a cell. The
        mark of ISO 6429 does not, and that is where DECSERA and DECSEL
        part: DECSEL reads both marks, and xterm's own conformance
        suite asks for each of the two.

        The cursor does not move.
        """
        self._erase_rectangle(self._rectangle(*_four(params, 0)), True)

    def _erase_rectangle(self, corners: tuple[int, int, int, int] | None, selective: bool) -> None:
        """
        Erase every cell of a rectangle that no mark holds back.

        **It leaves every continuation mark where it is**, even on a
        row it empties to the right margin. That is a decision and not
        a gap. xterm erases a rectangle in `ScrnFillRectangle`, which
        holds no `LineClrWrapped`, while `ClearRight` and
        `ClearBufRows` both hold one: the line oriented erases know
        about lines and a rectangle does not. libvterm has no opinion,
        because `src/state.c` has no case for the sequence.

        So a rectangle can leave a row that holds nothing and still
        says it continues the row above. Lillecarl/pyterm#144.
        """
        if corners is None:
            return
        top, left, bottom, right = corners
        if self.text_sizes.blocks:
            self.text_sizes.cover(self, top + self.line_offset, bottom + self.line_offset, left, right + 1)

        appearance = self.erase_appearance()
        erased = _ERASED_CACHE[" ", appearance] if appearance else None
        reads_the_marks = selective and self._protected_chars

        data_buffer = self.data_buffer
        line_offset = self.line_offset
        for row in range(top, bottom + 1):
            line = data_buffer[row + line_offset]
            self.touch(row + line_offset)
            for column in range(left, right + 1):
                if reads_the_marks:
                    cell = line.get(column)
                    if cell is not None and protection_of(cell) & Protection.DEC:
                        continue
                if erased is None:
                    line.pop(column, None)
                else:
                    line[column] = erased
            self.repair_wide_char(line, left)
            self.repair_wide_char(line, right + 1)

    def copy_rectangle(self, *params: int, **kwargs) -> None:
        """
        DECCRA ("CSI Pts ; Pls ; Pbs ; Prs ; Pps ; Ptd ; Pld ; Ppd $ v"):
        copy a rectangle to another place on the screen.

        The first four parameters name the rectangle to read. The sixth
        and the seventh name the top left corner to write it to, and
        the rectangle that lands there keeps the size of the one that
        was read. Both page numbers are ignored, because ptterm holds
        one page.

        The two rectangles may overlap, so every cell is read before
        any cell is written. A cell that holds nothing clears the cell
        it lands on.

        The cursor does not move.
        """
        corners = self._rectangle(*_four(params, 0))
        if corners is None:
            return
        top, left, bottom, right = corners

        target_top, target_left = self._corner(
            _param(params, 5),
            _param(params, 6),
        )
        if target_top >= self.lines or target_left >= self.columns:
            return

        # A rectangle that would hang over the edge is cut down to what
        # fits, and the rest of it is dropped.
        height = min(bottom - top + 1, self.lines - target_top)
        width = min(right - left + 1, self.columns - target_left)

        data_buffer = self.data_buffer
        line_offset = self.line_offset
        read = [
            [data_buffer[top + row + line_offset].get(left + column) for column in range(width)]
            for row in range(height)
        ]

        for row in range(height):
            line = data_buffer[target_top + row + line_offset]
            self.touch(target_top + row + line_offset)
            for column, cell in enumerate(read[row]):
                if cell is None:
                    line.pop(target_left + column, None)
                else:
                    line[target_left + column] = cell
            self.repair_wide_char(line, target_left)
            self.repair_wide_char(line, target_left + width)

    def change_attributes_in_area(self, *params: int, **kwargs) -> None:
        """
        DECCARA ("CSI Pt ; Pl ; Pb ; Pr ; Ps... $ r"): apply an SGR to
        the cells of an area, and leave the characters alone.

        Every SGR applies, colours included, as in kitty
        (`apply_sgr_to_cells`, kitty/cursor.c). The VT510 and xterm take
        only bold, underline, blink, reverse and hidden. No SGR is SGR 0,
        as in kitty and the VT510.

        A cell that holds nothing takes the attributes as a blank, so a
        program can paint a background on an area. kitty does that in
        both extents. xterm does it only in a rectangle and skips such a
        cell in a stream, which leaves kitty's colours out of a stream.
        Lillecarl/pyterm#897.
        """
        sgr = tuple(params[4:])
        self._restyle_area(params, lambda rendition: after_sgr(rendition, sgr))

    #: What DECRARA turns over for each parameter, as xterm reads them
    #: (`ScrnMarkRectangle`, xterm's screen.c). Zero is xterm's
    #: `SGR_MASK`, which leaves hidden out.
    REVERSIBLE: ClassVar[dict[int, tuple[str, ...]]] = {
        0: ("bold", "underline", "blink", "reverse"),
        1: ("bold",),
        4: ("underline",),
        5: ("blink",),
        7: ("reverse",),
        8: ("hidden",),
    }

    def reverse_attributes_in_area(self, *params: int, **kwargs) -> None:
        """
        DECRARA ("CSI Pt ; Pl ; Pb ; Pr ; Ps... $ t"): turn attributes
        over in the cells of an area. A cell that has one loses it, and
        a cell that lacks it gains it.

        kitty has no DECRARA, so this follows xterm. A colour has no
        reverse, and any other parameter changes nothing.
        """
        fields = [name for value in params[4:] if value is not None for name in self.REVERSIBLE.get(value, ())]
        if not fields:
            return

        def reverse(rendition: Rendition) -> Rendition:
            for name in fields:
                rendition = rendition._replace(**{name: not getattr(rendition, name)})
            return rendition

        self._restyle_area(params, reverse)

    def _restyle_area(self, params: tuple[int, ...], change: Callable[[Rendition], Rendition]) -> None:
        """
        Give each cell of the area that DECCARA and DECRARA name the
        rendition `change` makes of its own.

        DECSACE says what the area is. A rectangle takes the columns
        between the two corners on every row. A stream runs from the
        first corner to the end of its row, over every full row
        between, and to the second corner on the last row, as kitty and
        xterm both read it. A stream ignores the margins between rows.
        """
        stream = self.attribute_extent is not AttributeExtent.RECTANGLE
        corners = self._rectangle(*_four(params, 0), stream=stream)
        if corners is None:
            return
        top, left, bottom, right = corners

        restyled: dict[Appearance, Appearance] = {}

        def after(appearance: Appearance) -> Appearance:
            answer = restyled.get(appearance)
            if answer is None:
                rendition = change(appearance.rendition)
                answer = restyled[appearance] = (
                    appearance
                    if rendition == appearance.rendition
                    else appearance_of[rendition, appearance.hyperlink, appearance.hyperlink_id]
                )
            return answer

        data_buffer = self.data_buffer
        line_offset = self.line_offset
        last_column = self.columns - 1
        for row in range(top, bottom + 1):
            first = left if not stream or row == top else 0
            last = right if not stream or row == bottom else last_column
            line = data_buffer[row + line_offset]
            touched = False
            for column in range(first, last + 1):
                cell = line.get(column)
                old = PLAIN_APPEARANCE if cell is None else cell.appearance
                new = after(old)
                if new is old:
                    continue
                if isinstance(cell, ProtectedCell):
                    line[column] = _PROTECTED_CHAR_CACHE[cell.char, new, cell.protection]
                elif isinstance(cell, WrittenCell):
                    line[column] = _CHAR_CACHE[cell.char, new]
                else:
                    line[column] = _ERASED_CACHE[" " if cell is None else cell.char, new]
                touched = True
            if touched:
                self.touch(row + line_offset)

    # ------------------------------------------------------------------
    # The settings a program picks with one number.
    #
    # Each one reads a `parameters.py` enum, keeps the choice, and
    # reports it back when DECRQSS asks.

    def set_attribute_extent(self, *params: int, **kwargs) -> None:
        """
        DECSACE ("CSI Ps * x"): what DECCARA and DECRARA reach, a stream
        or a rectangle. DECRQSS reads it back.
        """
        value = _param(params, 0)
        if value in tuple(AttributeExtent):
            self.attribute_extent = AttributeExtent(value)

    def set_active_display(self, *params: int, **kwargs) -> None:
        """
        DECSASD ("CSI Ps $ }"): send the output to the status line.

        A pane draws no status line of its own, because pymux draws one
        for the whole window. So the setting is kept and the output
        stays on the screen.
        """
        value = _param(params, 0)
        if value in tuple(StatusDisplay):
            self.active_display = StatusDisplay(value)

    def set_status_line_type(self, *params: int, **kwargs) -> None:
        """
        DECSSDT ("CSI Ps $ ~"): what the status line holds.

        Kept, for the same reason as DECSASD.
        """
        value = _param(params, 0)
        if value in tuple(StatusLineType):
            self.status_line = StatusLineType(value)

    def set_conformance_level(self, *params: int, **kwargs) -> None:
        """
        DECSCL ("CSI Ps ; Ps " p"): the level this terminal answers at.

        A real DEC terminal drops the sequences above the level it is
        set to, and a hard reset comes with the change. ptterm reads
        the level for DECNCSM and answers every other sequence it
        knows whatever the level says.

        The second parameter picks the form of a C1 control that this
        terminal writes back. xterm's ctlseqs.txt gives it three values:
        1 is seven bit, which is the DEC factory default, and 0 and 2
        are both eight bit. It is optional, and level 1 ignores it.
        S7C1T and S8C1T set the same thing.
        """
        level = _param(params, 0)
        if level in tuple(ConformanceLevel):
            self.conformance_level = ConformanceLevel(level)
        if len(params) > 1 and self.conformance_level != ConformanceLevel.VT100:
            self.seven_bit_controls = params[1] == 1

    def set_lines_per_screen(self, *params: int, **kwargs) -> None:
        """
        DECSNLS ("CSI Ps * |"): how many lines the screen shows.

        On a VT420 the page can be longer than the screen, and this
        names the part that a reader sees. A pane is its own page, and
        pymux owns how big it is, so ptterm keeps the number and does
        not resize anything.
        """
        self.lines_per_screen = (_param(params, 0)) or self.lines

    def set_tab_stop(self) -> None:
        "Set a horizontal tab stop at cursor position."
        self.tabstops.add(self.pt_cursor_position.x)

    def clear_tab_stop(self, type_of: int | None = None, private: object = False) -> None:
        """Clears a horizontal tab stop in a specific way, depending
        on the ``type_of`` value:
        * ``0`` or nothing -- Clears a horizontal tab stop at cursor
          position.
        * ``3`` -- Clears all horizontal tab stops.

        A private marker makes another sequence, and it is not TBC.
        "CSI ? Pp g" is XTQFMTKEYS, which asks which form a key with a
        modifier goes out in. Lillecarl/pyterm#185.
        """
        if private is True:
            self.report_key_format_options(type_of)
            return
        if private:
            return
        if not type_of:
            # Clears a horizontal tab stop at cursor position, if it's
            # present, or silently fails if otherwise.
            self.tabstops.discard(self.pt_cursor_position.x)
        elif type_of == 3:
            self.tabstops = set()  # Clears all horizontal tab stops.

    def ensure_bounds(self, use_margins: bool | None = None) -> None:
        """Ensure that current cursor position is within screen bounds.

        :param bool use_margins: when ``True`` or when
                                 `PrivateMode.ORIGIN` is set,
                                 cursor is bounded by top and and bottom
                                 margins, instead of ``[0; lines - 1]``.
        """
        margins = self.margins
        if margins and (use_margins or PrivateMode.ORIGIN.flag in self.mode):
            top, bottom = margins
        else:
            top, bottom = 0, self.lines - 1

        cursor_position = self.pt_cursor_position
        line_offset = self.line_offset

        cursor_position.x = min(max(0, cursor_position.x), self.columns - 1)
        cursor_position.y = min(max(top + line_offset, cursor_position.y), bottom + line_offset)

        # A move of the cursor ends the wait to wrap. Every command
        # that places the cursor comes through here, so this is the one
        # place that has to say it. A tab is the exception, and it
        # never reaches this.
        self.pending_wrap = False

    # ------------------------------------------------------------------
    # Text at another size: kitty's OSC 66, and the DEC line attributes
    # that become it. `text_sizes.py` says what a block is and why
    # DECDWL draws wrong in kitty.

    def text_size(self, size: TextSize, line: str = "") -> None:
        """
        OSC 66: draw `size.text` in blocks of cells at the cursor, as
        kitty's `screen_handle_multicell_command` does. A width puts the
        whole text in one block; with none, each grapheme takes its own.
        kitty drops the control characters, and so does this.
        """
        text = "".join(character for character in size.text if character >= " " and not "\x7f" <= character <= "\x9f")
        if not text:
            return
        if size.width:
            self._put_block(replace(size, text=text), size.width * size.scale, line)
            return
        for piece in graphemes(text):
            self._put_block(replace(size, text=piece), character_width(piece) * size.scale, line)

    def _put_block(self, size: TextSize, columns: int, line: str) -> None:
        rows = size.scale
        top, bottom = self.margins or Margins(0, self.lines - 1)
        if columns > self.columns or rows > bottom - top + 1:
            return
        self._move_past_tall_blocks(columns)
        cursor = self.pt_cursor_position
        row = cursor.y - self.line_offset
        if rows > 1:
            if row <= bottom:
                extra = rows - (bottom - row + 1)
                if extra > 0:
                    self._scroll_region(extra)
                    cursor.y -= extra
            elif rows > self.lines - row:
                cursor.y -= rows - (self.lines - row)
        self.text_sizes.put(self, SizedBlock(cursor.x, cursor.y, columns, rows, size, self._appearance, line))
        if self.graphics.placements:
            self.graphics.cover(cursor.y, cursor.y + rows - 1, cursor.x, cursor.x + columns)
        cursor.x += columns
        self.pending_wrap = cursor.x >= self.columns
        self.max_y = max(self.max_y, cursor.y + rows - 1)

    def _tall_block_in(self, x: int, y: int, width: int) -> bool:
        return any(block.rows > 1 and block.meets(y, y, x, x + width) for block in self.text_sizes.blocks)

    def _move_past_tall_blocks(self, width: int) -> None:
        """
        Take the cursor to where a block `width` wide fits: past every
        block of more than one row on its line, and on to the next line
        when this one is full and autowrap is on. kitty's
        `move_cursor_past_multicell`, which also goes on to the next line
        with autowrap off when a tall block holds the end of this one.
        """
        columns = self.columns
        for _ in range(self.lines + 1):
            cursor = self.pt_cursor_position
            x = columns if self.pending_wrap else cursor.x
            while x + width <= columns:
                if not self._tall_block_in(x, cursor.y, width):
                    cursor.x = x
                    self.pending_wrap = False
                    return
                x += 1
            if PrivateMode.AUTOWRAP.flag in self.mode or self._tall_block_in(columns - width, cursor.y, width):
                self.carriage_return()
                self.linefeed()
                self.set_wrapped(self.pt_cursor_position.y)
            else:
                cursor.x = columns - width
                self.pending_wrap = False
                return

    def _draw_among_blocks(self, chars: str) -> None:
        """
        `draw`, one character at a time, on a screen that holds a block
        or a DEC line attribute. The spec's rules for text that lands on
        a block, in its order: a mark joins the block, text on the top
        row takes the block away, and text on a lower row goes past it.
        """
        sizes = self.text_sizes
        sizes.drawing = True
        try:
            for char in chars:
                cursor = self.pt_cursor_position
                dec = sizes.dec_line
                if dec is not None and dec.row != cursor.y:
                    sizes.dec_line = dec = None
                if dec is not None:
                    self._draw_on_a_dec_line(char, dec.kind)
                    continue
                if character_width(char) == 0:
                    if self._join_the_block(char):
                        continue
                else:
                    self._clear_the_way(character_width(char))
                self.draw(char)
        finally:
            sizes.drawing = False

    def _join_the_block(self, mark: str) -> bool:
        cursor = self.pt_cursor_position
        block = self.text_sizes.block_at(cursor.x - 1, cursor.y)
        if block is None:
            return False
        block.size = replace(block.size, text=block.size.text + mark)
        self.touch_rows(range(block.y, block.y + block.rows))
        return True

    def _clear_the_way(self, width: int) -> None:
        "Make room for a character `width` wide at the cursor, by the spec's rules."
        sizes = self.text_sizes
        if self.pending_wrap and PrivateMode.AUTOWRAP.flag in self.mode:
            self.carriage_return()
            self.linefeed()
            self.set_wrapped(self.pt_cursor_position.y)
        cursor = self.pt_cursor_position
        for _ in range(self.columns):
            block = next(
                (found for x in range(cursor.x, cursor.x + width) if (found := sizes.block_at(x, cursor.y))), None
            )
            if block is None:
                return
            if block.y == cursor.y:
                sizes.remove(self, block, spaces=cursor.x != block.x)
            else:
                cursor.x = block.x + block.columns

    def _translate_one(self, char: str) -> str:
        "`char` through the character set that `draw` would use for it."
        if self.single_shift is None:
            return char.translate(self.g_charsets[self.gl])
        shift, self.single_shift = self.single_shift, None
        return char.translate(self.g_charsets[shift])

    def _dec_size(self, text: str, kind: str, row: int) -> TextSize:
        """
        The OSC 66 that draws `text` on a line of `kind` at buffer row
        `row`. DECDHL's top half takes two rows, and on the last row of
        the region it has only one, so it draws as double width.
        """
        _top, bottom = self.margins or Margins(0, self.lines - 1)
        if kind == Sharp.DECDHL_TOP and row - self.line_offset < bottom:
            return TextSize(text, scale=2)
        return TextSize(text, width=2 * character_width(text))

    def _draw_on_a_dec_line(self, char: str, kind: str) -> None:
        text = self._translate_one(char)
        self.last_character = char
        if character_width(text) == 0:
            self._join_the_block(text)
            return
        cursor = self.pt_cursor_position
        if kind == Sharp.DECDHL_BOTTOM:
            block = self.text_sizes.block_at(cursor.x, cursor.y)
            if block is not None and block.y < cursor.y:
                # The top half above already draws this text.
                cursor.x = min(cursor.x + 2 * character_width(text), self.columns)
                self.pending_wrap = cursor.x >= self.columns
                return
        self.text_size(self._dec_size(text, kind, cursor.y), line=kind)

    def double_height_top(self) -> None:
        'DECDHL ("ESC # 3"): the line is the top half of text twice as high.'
        self._line_attribute(Sharp.DECDHL_TOP)

    def double_height_bottom(self) -> None:
        'DECDHL ("ESC # 4"): the line is the bottom half of text twice as high.'
        self._line_attribute(Sharp.DECDHL_BOTTOM)

    def single_width(self) -> None:
        'DECSWL ("ESC # 5"): the line goes back to text of one size.'
        self._line_attribute(Sharp.DECSWL)

    def double_width(self) -> None:
        'DECDWL ("ESC # 6"): the line is text twice as wide. kitty draws it wrong; `text_sizes.py` says why.'
        self._line_attribute(Sharp.DECDWL)

    def _line_attribute(self, kind: Sharp) -> None:
        """
        Turn the text of the cursor's line into blocks of `kind`, and
        hold `kind` for what the program writes on the line next. The
        first half of the line is what a VT100 shows on a line twice as
        wide, and it keeps the rest out of sight. DECSWL turns the blocks
        back into text and shows the rest again.

        The cursor keeps its column counted in the line's own cells, so
        it moves to twice its column on a line that turns double and back
        to half on one that turns single. xterm and libvterm agree:
        "CSI 1;3H ESC # 6 ab" draws "a" in the fifth column.
        """
        sizes = self.text_sizes
        cursor = self.pt_cursor_position
        y = cursor.y
        half = self.columns // 2
        was_double = sizes.dec_line is not None and sizes.dec_line.row == y
        self._single_width_line(y)
        if kind == Sharp.DECSWL:
            sizes.dec_line = None
            if was_double:
                cursor.x //= 2
            return
        if not was_double:
            cursor.x = min(2 * cursor.x, 2 * (half - 1))
        row = self.data_buffer[y]
        texts = []
        held = {}
        for column, cell in sorted(row.items()):
            if sizes.block_at(column, y) is not None:
                continue
            del row[column]
            if column >= half:
                held[column] = cell
            elif cell.char:
                texts.append((column, cell))
        if held:
            sizes.held[y] = held
        for column, cell in texts:
            size = self._dec_size(cell.char, kind, y)
            columns = 2 * character_width(cell.char)
            if 2 * column + columns <= self.columns:
                sizes.put(self, SizedBlock(2 * column, y, columns, size.scale, size, cell.appearance, kind))
        sizes.dec_line = DecLine(y, kind)
        self.touch(y)

    def _single_width_line(self, y: int) -> None:
        "Put the text of the DEC blocks on line `y` back in its cells, at one size, and the held cells after it."
        sizes = self.text_sizes
        row = self.data_buffer[y]
        for block in [block for block in sizes.blocks if block.line and block.y == y]:
            sizes.remove(self, block)
            column = block.x // 2
            for piece in graphemes(block.size.text):
                row[column] = _CHAR_CACHE[piece, block.appearance]
                if character_width(piece) > 1:
                    row[column + 1] = _CHAR_CACHE["", block.appearance]
                column += character_width(piece)
        for column, cell in sizes.held.pop(y, {}).items():
            if column < self.columns:
                row[column] = cell
        self.touch(y)

    # ------------------------------------------------------------------
    # The pattern that shows the shape of a screen.
    #
    # DECALN, "ESC # 8". The other four are the line attributes, which
    # become text at another size.

    def alignment_display(self) -> None:
        """
        DECALN ("ESC # 8"): fill the screen with "E".

        The margins go back to the whole screen and the cursor goes
        home afterwards. The DEC manuals say so and kitty does both;
        libvterm does neither.

        Every cell holds a character that a program asked for, so it
        comes out of the cache that `draw` uses. A plain `Cell` reads as
        a cell that nobody wrote, which is what an erase leaves, and
        anything that tells the two apart then reads a blank screen.
        """
        self.text_sizes.clear()
        for y in range(self.lines):
            line = self.data_buffer[y + self.line_offset]
            self.touch(y + self.line_offset)
            for x in range(self.columns):
                line[x] = _CHAR_CACHE["E", PLAIN_APPEARANCE]
        self.margins = None
        self.horizontal_margins = None
        self.cursor_position()

    def _forget_the_wrap_marks(self, rows) -> None:
        """
        Take the continuation mark off these lines, without making a
        line that is not there.

        A row that loses its mark counts as written: a reader that
        copies rows by their count (`pyte.grid`) holds the mark too, and
        an erase on the row above changes nothing else on this one.
        """
        data_buffer = self.page.data_buffer
        for row in rows:
            line = data_buffer.get(row)
            if line is not None and line.wrapped:
                line.wrapped = False
                self.touch(row)

    # ------------------------------------------------------------------
    # How the characters after this are drawn.
    #
    # SGR builds a `Rendition` and "OSC 8" opens a hyperlink. The two
    # arrive apart and a cell holds both, as one interned `Appearance`.

    def select_graphic_rendition(self, *attrs_tuple: int, private: bool = False) -> None:
        """
        SGR ("CSI Ps m"): the style of the cells that come next.

        A private marker makes another sequence, and none of them is
        SGR. "CSI > Ps m" is XTMODKEYS, which says how much modifier
        information a group of keys carries, and "CSI ? Ps m" asks
        what it is set to. Reading either as SGR turns the underline
        on, and everything the program draws after it carries a line
        it never asked for.
        """
        if private == ">":
            self.set_key_modifier_options(*attrs_tuple)
            return
        if private is True:
            self.report_key_modifier_options(*attrs_tuple)
            return
        if private:
            return

        self._rendition = after_sgr(self._rendition, attrs_tuple)
        self._rebuild_appearance()

    def write_mark(self) -> int:
        "This moment, for `changes_since`. (`pyte.freeze.Freezer` asks.)"
        return self.writes

    def changes_since(self, mark: int) -> list[tuple[defaultdict[int, Row], list[int]]] | None:
        """
        The rows of the buffer in front written since `mark`, or `None`
        when a reset, a switch or a reflow replaced the buffer and every
        row may have moved. A parked buffer takes no writes: the switch
        that brings it back says `None`.
        """
        if self.everything_at > mark:
            return None
        return [(self.data_buffer, [row for row, at in self.written_at.items() if at > mark])]

    def after_thaw(self) -> None:
        """
        Rebuild what `KEEP` calls rebuilt, once `pyte.freeze.thaw` has
        written the saved fields.

        The two flags only let a write skip work, so true is always
        safe: it costs a lookup until the next reset clears them.
        """
        self.data_buffer = self.page.data_buffer
        self._rebuild_appearance()
        self._wide_chars = True
        self._protected_chars = True

    def _rebuild_appearance(self) -> None:
        """
        What a cell drawn now carries: the rendition and the hyperlink.

        A hyperlink is not a rendition. "OSC 8" opens one and "CSI m"
        says nothing about it, so the two are kept apart and joined
        here.

        This runs once per SGR sequence and once per "OSC 8", and never
        per cell. `draw` reaches for the answer.
        """
        target = self.hyperlink
        self._appearance = appearance_of[
            self._rendition,
            target,
            # An id outside a link joins nothing to nothing.
            self.hyperlink_id if target else "",
        ]

    def set_hyperlink(self, target: str, link_id: str = "") -> None:
        """
        Open a hyperlink, or close the one that is open.

        Every cell that a program draws from here on carries the target
        and the id, until the program sends an empty target.

        The id joins the pieces of one link. A program that writes a
        link across two lines gives both pieces one id, and the
        terminal of the user then highlights both when a pointer rests
        on either. So a new id opens a new link, even when the target
        does not change.
        """
        if (target, link_id) == (self.hyperlink, self.hyperlink_id):
            return
        self.hyperlink = target
        self.hyperlink_id = link_id
        self._rebuild_appearance()

    # Colour scheme that a pane is told about ("CSI ? 996 n"). pymux
    # renders a dark background, so a pane that asks gets the dark
    # answer.
    color_scheme = ColorScheme.DARK

    #: What "CSI ? Ps n" answers about a part that this terminal does
    #: not have. Each one has a legal answer that says "no", and a
    #: program that asks has to read one: a query with no answer leaves
    #: the program waiting, and leaves every answer after it one place
    #: out of step.
    _DEVICE_STATUS_ANSWERS = {
        # DSRPrinterPort. 13 is "no printer".
        15: CsiSequence(DSR, (13,), Marker.QUESTION),
        # DSRUDKLocked. 20 is "unlocked". Nothing here defines a key,
        # so nothing can lock one either.
        25: CsiSequence(DSR, (20,), Marker.QUESTION),
        # DSRKeyboard: 27, then the language, the state and the type.
        # 1 is North American, 0 is ready and 5 is a PC keyboard.
        26: CsiSequence(DSR, (27, 1, 0, 5), Marker.QUESTION),
        # DSRLocatorStatus. 50 is "no locator". DECELR is not here, so
        # there is no locator to report on.
        55: CsiSequence(DSR, (50,), Marker.QUESTION),
        # DSRLocatorId: 57, then the kind of pointing device. 0 is
        # "not known".
        56: CsiSequence(DSR, (57, 0), Marker.QUESTION),
        # The room left for a macro, in bytes. This terminal holds no
        # macro and defines none, so there is no room. The answer
        # carries no private marker.
        62: CsiSequence(Csi.DECMSR, (0,)),
        # DSRDataIntegrity. 70 is "no error since the last report".
        75: CsiSequence(DSR, (70,), Marker.QUESTION),
        # DSRMultipleSessionStatus. 83 is "not configured for more
        # than one session". A pane is a session of pymux, not of the
        # terminal.
        85: CsiSequence(DSR, (83,), Marker.QUESTION),
    }

    # ------------------------------------------------------------------
    # Reports and queries: everything a program can ask, and the answer.
    #
    # Not one of these holds state of its own. Each reads the screen and
    # answers through `reply`, with a class of `pyte.sequences`.

    def report_device_status(self, data: int = 0, *args, private=False, **kwargs) -> None:
        """
        Answer a device status report.

        "CSI 5 n" asks whether the terminal is well, "CSI 6 n" asks for
        the cursor position and "CSI ? 6 n" asks for it with the page
        number. "CSI ? 996 n" asks which colour scheme the terminal
        uses.

        The rest of "CSI ? Ps n" asks about a printer, a keyboard, a
        locator or a macro. This terminal has none of those, and each
        one has a legal answer that says so.

        Unknown reports are ignored. The private marker arrives as the
        `private` keyword; it must not raise, or one sequence would
        stop the whole pane.
        """
        if private is True and data == 996:
            self.reply(ColorSchemeReport(self.color_scheme))
            return

        if private is True and data == 63:
            # DECCKSR: the checksum of the macros, as "DCS Pid ! ~
            # xxxx ST". No macro is defined, so the sum is zero.
            pid = args[0] if args else 0
            self.reply(ChecksumReport(pid, 0))
            return

        if private is True and data in self._DEVICE_STATUS_ANSWERS:
            self.reply(self._DEVICE_STATUS_ANSWERS[data])
            return

        if data == 6:
            y, x = self.reported_position
            if private is True:
                # DECXCPR: a pane is one page.
                self.reply(CursorPositionReport(y, x, page=1))
            else:
                self.reply(CursorPositionReport(y, x))
            return

        if data == 5 and private is False:
            self.reply(StatusReport(DeviceStatus.OK))

    def unscroll(self, count: int | None = None, *args, **kwargs) -> None:
        """
        Kitty's unscroll ("CSI Ps SP D").

        Move the screen down by `count` lines and bring the lines above
        it back from the scroll buffer. A shell uses it when a
        full-screen program ends: the lines that the program covered
        come back instead of leaving blank space under the prompt.

        The lines that leave the bottom of the screen are dropped, and
        the cursor keeps its position on the screen. Nothing happens
        when there is no history left to pull from.
        """
        count = count or 1
        count = min(count, self.line_offset, self.lines)
        if count <= 0:
            return

        data_buffer = self.data_buffer
        for row in range(self.max_y - count + 1, self.max_y + 1):
            data_buffer.pop(row, None)
            self.touch(row)

        self.max_y -= count
        self.graphics.prune_below(self.max_y)
        self.text_sizes.prune_below(self.max_y)

        # The screen slides down over rows that a prune took away, and
        # a program may write on them again. `history_floor` says that
        # no row lives under it, so it has to follow: without this, a
        # row written at the new top of the screen sits under the floor,
        # and the next prune walks from the floor and never reaches it.
        #
        # Lowering the floor is always safe. It says where a prune
        # starts looking, and looking lower finds nothing that is not
        # there.
        self.history_floor = min(self.history_floor, self.line_offset)

        cursor_position = self.pt_cursor_position
        cursor_position.y = max(0, cursor_position.y - count)
        self.ensure_bounds()

        # The screen has slid down over rows of the history, and a
        # reflow leaves the history at the width it was written at. So
        # the rows that just arrived may be laid out at another width,
        # and this is the one path that brings such a row back onto the
        # screen. Lay them out again. Lillecarl/pyterm#137.
        #
        # **Not on the alternate screen**, which does not reflow at all
        # (Lillecarl/pyterm#194). There is no history above it to slide
        # over, so there is nothing here to lay out again -- but
        # `reflow_floor` belongs to the screen and not to the page, so
        # it still carries the number the primary page left, and
        # without this the alternate page would be reflowed by the back
        # door.
        if not self.in_alternate_screen and self.line_offset < self.reflow_floor:
            # The height did not change here, so the last row of the
            # screen is the one the buffer was written into.
            self._reflow(self.line_offset + self.lines - 1)

    def scroll_cursor_to_bottom(self) -> int:
        """
        kitty's `scroll_prompt_to_bottom`: unscroll by the empty rows under
        the cursor, so the cursor's row lands on the bottom row and the
        history fills the rows above. The cursor moves down with its text,
        which `unscroll` alone does not do. Only on the main screen, and
        never past the history there is. Answers how many rows came back.
        """
        if self.in_alternate_screen:
            return 0
        cursor = self.pt_cursor_position
        bottom = self.line_offset + self.lines - 1
        row = bottom
        while row > cursor.y and all(cell.char in ("", " ") for cell in self.data_buffer.get(row, {}).values()):
            row -= 1
        count = min(bottom - row, self.line_offset)
        if count <= 0:
            return 0
        kept = cursor.y
        self.unscroll(count)
        cursor.y = kept
        self.ensure_bounds()
        return count

    def placeholder_runs(self, first_row: int, last_row: int) -> list[PlaceholderRun]:
        """
        The unicode placeholder runs between two rows of the scroll
        buffer, for an embedder that draws the images.

        The runs that sit on top of each other come back as one
        rectangle, so a screen full of one image is one run and not one
        per line.

        The answer is empty while the pane holds no virtual placement,
        so a pane that shows no image pays nothing for the scan.
        """
        if not self.graphics.has_virtual_placements:
            return []

        data_buffer = self.page.data_buffer
        columns = self.columns
        runs: list[PlaceholderRun] = []
        for row in range(first_row, last_row + 1):
            line = data_buffer.get(row)
            if line:
                runs.extend(runs_in_line(line, columns, row))
        return merge_runs(runs)

    def report_version(self, *params: int, private: object = False, **kwargs) -> None:
        """
        XTVERSION ("CSI > q"): the name and the version of the terminal.

        Programs read it to decide which extensions they may use. The
        answer is `version()`, which names ptterm unless the owner of
        the screen says otherwise. A plain "CSI Ps q" is DECLL, which
        loads the keyboard lights of a real VT220; it is ignored.
        """
        if private != ">":
            return
        self.reply(VersionReport(self.version()))

    #: The private modes that this screen acts on. DECRQM answers for
    #: these; every other mode is reported as not recognised, so that a
    #: program falls back instead of trusting an answer we invent.
    _known_private_modes = frozenset(
        [
            PrivateMode.APPLICATION_CURSOR_KEYS,
            PrivateMode.COLUMNS_132,
            PrivateMode.CURSOR_BLINK,
            PrivateMode.REVERSE_VIDEO,
            PrivateMode.ORIGIN,
            PrivateMode.AUTOWRAP,
            PrivateMode.SHOW_CURSOR,
            PrivateMode.ALLOW_80_TO_132,
            PrivateMode.MORE_FIX,
            PrivateMode.REVERSE_WRAP,
            PrivateMode.ALTERNATE_SCREEN,
            PrivateMode.LEFT_RIGHT_MARGIN,
            PrivateMode.NO_CLEAR_ON_COLUMN_CHANGE,
            PrivateMode.REVERSE_WRAP_ANYWHERE,
            PrivateMode.MOUSE_REPORTING,
            PrivateMode.BUTTON_EVENT_MOUSE,
            PrivateMode.ANY_EVENT_MOUSE,
            PrivateMode.FOCUS_EVENTS,
            PrivateMode.SGR_MOUSE,
            PrivateMode.ALTERNATE_SCROLL,
            PrivateMode.URXVT_MOUSE,
            PrivateMode.SGR_PIXEL_MOUSE,
            PrivateMode.ALTERNATE_SCREEN_AGAIN,
            PrivateMode.SAVE_CURSOR,
            PrivateMode.ALTERNATE_SCREEN_WITH_CURSOR,
            PrivateMode.BRACKETED_PASTE,
            PrivateMode.SYNCHRONIZED_OUTPUT,
            PrivateMode.GRAPHEME_CLUSTERS,
            PrivateMode.INBAND_RESIZE,
            PrivateMode.PASTE_EVENTS,
        ]
    )

    #: The same for the modes without a private marker.
    _known_ansi_modes = frozenset([AnsiMode.INSERT_REPLACE, AnsiMode.LINE_FEED_NEW_LINE])

    #: The modes that a terminal knows about and never implements.
    #: DECRQM answers 4 for these, which reads as "permanently reset".
    #:
    #: That is a different answer from 0. A 0 says "I never heard of
    #: this mode", and a program then has to guess. A 4 says "the mode
    #: exists, and it can never be on", which is the truth here and
    #: what a program needs to stop asking.
    #:
    #: These twelve come from the ANSI standard. No terminal that
    #: anybody uses implements one of them, and xterm answers 4 for
    #: every one.
    _permanently_reset_ansi_modes = frozenset(
        [
            AnsiMode.GUARDED_AREA_TRANSFER,
            AnsiMode.STATUS_REPORT_TRANSFER,
            AnsiMode.VERTICAL_EDITING,
            AnsiMode.HORIZONTAL_EDITING,
            AnsiMode.POSITIONING_UNIT,
            AnsiMode.FORMAT_EFFECTOR_ACTION,
            AnsiMode.FORMAT_EFFECTOR_TRANSFER,
            AnsiMode.MULTIPLE_AREA_TRANSFER,
            AnsiMode.TRANSFER_TERMINATION,
            AnsiMode.SELECTED_AREA_TRANSFER,
            AnsiMode.TABULATION_STOP,
            AnsiMode.EDITING_BOUNDARY,
        ]
    )

    #: The same for the modes with a private marker.
    _permanently_reset_private_modes = frozenset(
        [
            PrivateMode.HORIZONTAL_CURSOR_COUPLING,
        ]
    )

    #: The modes that this screen keeps and does not act on.
    #:
    #: A mode here is remembered: a set makes DECRQM answer 1, and a
    #: reset makes it answer 2. Nothing else happens. That is a third
    #: thing, beside a mode this screen acts on and a mode that can
    #: never be on, and the three need three answers.
    #:
    #: The reason to keep one is that a program writes a mode and reads
    #: it back to learn whether the terminal took it. An answer of 0
    #: sends that program to a guess. Every mode here is one that xterm
    #: keeps as well.
    #:
    #: The comment on each line says what the mode would do. Four of
    #: them name real behaviour that ptterm does not have yet, and
    #: `tests/DEVIATIONS.md` carries them.
    _remembered_ansi_modes = frozenset(
        [
            AnsiMode.KEYBOARD_LOCKED,  # :todo: drop the input.
            AnsiMode.LOCAL_ECHO,  # :todo: echo it.
        ]
    )

    #: The same for the modes with a private marker.
    _remembered_private_modes = frozenset(
        [
            # A pane draws as fast as it can, and holds no printer.
            PrivateMode.SLOW_SCROLL,
            PrivateMode.PRINT_FORM_FEED,
            PrivateMode.PRINT_EXTENT,
            # These two name real behaviour. :todo: act on them.
            #
            # The application keypad and DECBKM were here as well, and
            # both are acted on now: `Screen.encode_key` reads them.
            # They stay in the set because the set is what `report_mode`
            # answers from, and a mode that is acted on is a mode a
            # program may ask about.
            PrivateMode.HEBREW_KEYBOARD,
            PrivateMode.NATIONAL_CHARSETS,
            PrivateMode.APPLICATION_KEYPAD,
            PrivateMode.BACKARROW_IS_BACKSPACE,
        ]
    )

    def report_mode(self, *params: int, private: object = False, **kwargs) -> None:
        """
        DECRQM ("CSI ? Ps $ p" and "CSI Ps $ p"): is this mode set?

        The answer is "CSI ? Ps ; Pm $ y". Pm is 1 for set, 2 for reset,
        4 for a mode that exists and can never be on, and 0 for a mode
        that this screen never heard of.

        A mode gets 1 or 2 when this screen keeps it, whether it acts
        on the mode or not. A program writes a mode and reads it back
        to learn whether the terminal took it, and a 0 sends that
        program to a guess. `_remembered_ansi_modes` names the ones
        that are kept and not acted on.

        DECRQM arrived with the VT320. A program that asked for an
        earlier terminal with DECSCL hears nothing at all, which is
        what a real one does.
        """
        if self.conformance_level < ConformanceLevel.VT300:
            return

        number = _param(params, 0)
        is_private = private is True

        if is_private:
            permanent = number in self._permanently_reset_private_modes
            known = (
                number in self._known_private_modes or number in self._remembered_private_modes
            ) and self._embedder_carries(number)
            # DECSCUSR writes the blink as well, so the answer comes
            # from the shape, which is the one value that both
            # sequences write.
            if number == PrivateMode.CURSOR_BLINK:
                enabled = self.cursor_blinks
            elif flag_of(number) in self._ALTERNATE_SCREEN_MODES:
                # xterm reads all three from the one page in front.
                enabled = self.in_alternate_screen
            else:
                enabled = flag_of(number) in self.mode
        else:
            permanent = number in self._permanently_reset_ansi_modes
            known = number in self._known_ansi_modes or number in self._remembered_ansi_modes
            enabled = number in self.mode

        if permanent:
            state = ModeState.PERMANENTLY_RESET
        elif not known:
            state = ModeState.UNKNOWN
        else:
            state = ModeState.SET if enabled else ModeState.RESET

        self.reply(ModeReport(number, state, private=is_private))

    def set_cursor_style(self, *params: int, **kwargs) -> None:
        """
        DECSCUSR ("CSI Ps SP q"): the shape of the cursor.

        The shape belongs to the pane. What draws the pane reads
        `cursor_style` and puts the shape on the terminal of the user,
        so a pane that asks for a bar gets one. A program that sets a
        shape also asks for it back, and it reads what it wrote.

        With ">" it is kitty's multiple cursors protocol instead.
        """
        if kwargs.get("private") == Marker.GREATER:
            self.multiple_cursors(*params)
            return
        style = _param(params, 0)
        if style == 0:
            self.cursor_style = DEFAULT_CURSOR_STYLE
        elif style in iter(CursorShape):
            self.cursor_style = CursorShape(style)
        else:
            # A number no shape has. Nothing is asked for, so nothing
            # changes, and the ask below would be a lie.
            return
        self.cursor_style_asked = True

    def multiple_cursors(self, *params: Parameter) -> None:
        """
        kitty's multiple cursors ("CSI > SHAPE ; WHERE : COORDINATES ...
        SP q"): set or clear extra cursors, set their colours, or answer
        what is set. Lillecarl/pyterm#893.

        Each parameter after the first is one group, as kitty's parser
        splits them: a kind, then its coordinates as subparameters.
        """
        if not params:
            self.reply(ExtraCursorsSupport(SUPPORTED))
            return
        first, groups = params[0], params[1:]
        if not isinstance(first, int):
            return
        extra = self.extra_cursors
        if not groups:
            if first == ExtraCommand.ASK_CURSORS:
                self.reply(ExtraCursorsReport(tuple(extra.listed())))
            elif first == ExtraCommand.ASK_COLORS:
                self.reply(ExtraCursorColorsReport(extra.text_color, extra.cursor_color))
            return
        try:
            shape: ExtraShape | ExtraCommand = (
                ExtraCommand(first)
                if first in (ExtraCommand.TEXT_COLOR, ExtraCommand.CURSOR_COLOR)
                else ExtraShape(first)
            )
        except ValueError:
            return
        main = (self.pt_cursor_position.y - self.line_offset, self.pt_cursor_position.x)
        for group in groups:
            numbers = [0 if number is None else number for number in (group if isinstance(group, tuple) else (group,))]
            if isinstance(shape, ExtraCommand):
                extra.set_color(shape, numbers)
            else:
                extra.set_shape(shape, numbers[0], numbers[1:], self.lines, self.columns, main)

    def set_cursor_blink(self, blinking: bool) -> None:
        """
        Turn the blinking of the cursor on or off, and keep its shape.

        Mode 12 says only whether the cursor blinks. DECSCUSR says the
        shape and the blinking together, so this writes the same value:
        the blinking shape of a pair is the odd number, and the steady
        one is the number after it.
        """
        style = self.cursor_style
        if blinking and style % 2 == 0:
            self.cursor_style = CursorShape(style - 1)
        elif not blinking and style % 2 == 1:
            self.cursor_style = CursorShape(style + 1)
        self.cursor_style_asked = True

    @property
    def cursor_blinks(self) -> bool:
        "True when the cursor of this screen blinks."
        return self.cursor_style % 2 == 1

    def report_setting(self, name: str) -> None:
        """
        DECRQSS ("DCS $ q <name> ST"): the current value of a setting.

        The answer is "DCS 1 $ r <value> <name> ST" for a setting that
        this screen keeps, and "DCS 0 $ r ST" for one that it does not.
        """
        if name == "m":
            value = parameters_of(self._rendition)
        elif name == " q":
            value = "%i" % self.cursor_style
        elif name == "r":
            margins = self.margins or Margins(0, self.lines - 1)
            value = "%i;%i" % (margins.top + 1, margins.bottom + 1)
        elif name == "s":
            left, right = self.left_right
            value = "%i;%i" % (left + 1, right + 1)
        elif name == '"q':
            # DECSCA: does a selective erase leave the cells that come
            # next alone?
            value = "1" if self.protection & Protection.DEC else "0"
        elif name == "*x":
            value = "%i" % self.attribute_extent
        elif name == "$}":
            value = "%i" % self.active_display
        elif name == "$~":
            value = "%i" % self.status_line
        elif name == '"p':
            # 1 names seven bit controls and 2 names eight, the way
            # DECSCL reads them. 0 also means eight bit on the way in,
            # and the answer picks one of the two names.
            value = "%i;%i" % (
                self.conformance_level,
                1 if self.seven_bit_controls else 2,
            )
        elif name == "*|":
            value = "%i" % self.lines_per_screen
        elif name == "t":
            # DECSLPP: the lines of the page. A pane is its own page,
            # so the answer is how tall the pane is.
            #
            # "CSI Ps t" with Ps of 24 or more asks for a page of that
            # many lines, and xterm resizes its window. ptterm does not
            # take it: pymux owns how tall a pane is, and one pane
            # cannot move another one. So the answer is the truth about
            # this pane and not the number a program asked for.
            # `tests/DEVIATIONS.md` carries it.
            value = "%i" % self.lines
        else:
            self.reply(SettingReport(code=0))
            return

        self.reply(SettingReport(value + name))

    def report_capabilities(self, query: str) -> None:
        """
        XTGETTCAP ("DCS + q <names> ST"): what this terminal can do.

        The names arrive as hexadecimal, separated by semicolons, and
        each one is answered on its own. "1 + r" carries a capability
        that this terminal has and "0 + r" one that it does not.

        This is what a program asks when the database of the machine
        it runs on says nothing useful, which is every time it runs
        over ssh.
        """
        for encoded in query.split(";"):
            try:
                name = bytes.fromhex(encoded).decode("ascii")
            except ValueError:
                self.reply(CapabilityReport(encoded, known=False))
                continue

            value = CAPABILITIES.get(name)
            if value is None:
                self.reply(CapabilityReport(encoded, known=False))
            elif value is True:
                self.reply(CapabilityReport(encoded))
            else:
                self.reply(CapabilityReport(encoded, str(value)))

    def report_window(self, *params: int, private: object = False, **kwargs) -> None:
        """
        Window manipulation ("CSI Ps t").

        With the private marker the same final byte is SM_Title
        ("CSI > Ps t"), which sets a title mode. xterm reads the two
        apart by the marker, and so does this: without it, "CSI > 4 t"
        would ask for a resize in pixels.

        The sizes and the titles are answered. A pane has no window of
        its own, so it cannot move, iconify or maximize one, and it
        ignores every operation that asks for that.

        Three of them ask for a size: DECSLPP ("CSI Ps t" with a Ps of
        24 or more), and the two forms of a resize, in cells and in
        pixels. Those go to `resize_func`, and the embedder decides.
        pymux asks the person first, because a pane sits in a layout
        and making one taller makes another shorter.

        A pane that draws images asks for the cell size (16) to work out
        how many cells an image covers. The answer is the size that
        `pyte.images` assumes, so both sides count alike.
        """
        if private == ">":
            self.titles.change_modes(params, True)
            return

        what = _param(params, 0)
        which = _param(params, 1)

        if what >= FIRST_PAGE_LENGTH:
            # DECSLPP: a page of `what` lines, and the columns stay.
            self.resize_func(what, None)
        elif what == WindowOp.RESIZE_CHARS:
            self._resize_in_cells(params)
        elif what == WindowOp.RESIZE_PIXELS:
            self._resize_in_pixels(params)
        elif what == WindowOp.REPORT_ICON_LABEL:
            self.reply(TitleReport(TitleKind.ICON, self.titles.to_report(self.titles.icon)))
        elif what == WindowOp.REPORT_WINDOW_TITLE:
            self.reply(TitleReport(TitleKind.WINDOW, self.titles.to_report(self.titles.window)))
        elif what == WindowOp.PUSH_TITLE:
            self.titles.push()
        elif what == WindowOp.POP_TITLE:
            self.titles.pop(which)
        elif what == WindowOp.REPORT_CELL_SIZE_PIXELS:
            # Cell size in pixels: height first, then width.
            self.reply(CellSizeReport(self.cell_height, self.cell_width))
        elif what == WindowOp.REPORT_TEXT_AREA_CHARS:
            self.reply(TextAreaCellsReport(self.lines, self.columns))
        elif what == WindowOp.REPORT_TEXT_AREA_PIXELS:
            self.reply(TextAreaPixelsReport(self.lines * self.cell_height, self.columns * self.cell_width))
        elif what == WindowOp.REPORT_SCREEN_SIZE_CHARS:
            # How much room there is, in cells.
            #
            # For a window that is the display it stands on. A pane
            # stands on no display: it draws where the embedder puts
            # it and it cannot take more. So the room it has is the
            # room it already fills, and the honest answer is its own
            # size.
            #
            # A program reads this to learn how large it could become.
            # Naming a screen it cannot reach would send it asking for
            # a size that nothing can give.
            self.reply(ScreenCellsReport(self.lines, self.columns))
        elif what == WindowOp.REPORT_SCREEN_SIZE_PIXELS:
            # The same room, counted in pixels.
            self.reply(ScreenPixelsReport(self.lines * self.cell_height, self.columns * self.cell_width))

    def _resize_in_cells(self, params: tuple[int, ...]) -> None:
        """
        "CSI 8 ; Ph ; Pw t": ask for Ph rows and Pw columns.

        A zero means "as much as there is", and a missing number means
        "leave this one alone". xterm reads them that way, and a
        program sends "CSI 8 ; 0 ; 80 t" to keep its height.
        """
        self.resize_func(
            self._wanted(params, 1, self.MAX_LINES),
            self._wanted(params, 2, self.MAX_COLUMNS),
        )

    def _resize_in_pixels(self, params: tuple[int, ...]) -> None:
        """
        "CSI 4 ; Ph ; Pw t": as many cells as fit in Ph by Pw pixels.

        A pane holds no pixels, so it counts them in the cell size it
        was told. **That has to be the size the pane reports for a
        cell**, which is why both read `cell_width` and `cell_height`:
        a program asks "CSI 16 t", multiplies, and asks for that many
        pixels, and it must get back the cells it worked out.
        """
        lines = self._wanted(params, 1, None)
        columns = self._wanted(params, 2, None)
        self.resize_func(
            self.MAX_LINES if lines == 0 else None if lines is None else max(1, lines // self.cell_height),
            self.MAX_COLUMNS if columns == 0 else None if columns is None else max(1, columns // self.cell_width),
        )

    @staticmethod
    def _wanted(params: tuple[int, ...], index: int, whole: int | None) -> int | None:
        """
        One number of a resize: how many, all of them, or leave it.

        A missing number leaves that side as it is, and None says so. A
        zero asks for the whole screen, and `whole` is what that means.
        """
        if len(params) <= index:
            return None
        value = params[index]
        return whole if value == 0 else value

    #: What "as much as there is" means. Nothing here knows how big the
    #: screen of the person is, so the embedder cuts these down to what
    #: it really has.
    MAX_LINES = 10000
    MAX_COLUMNS = 10000

    #: How many titles "CSI 22 t" remembers. xterm keeps ten, and a
    #: program that pushes and never pops must not grow the pane.
    def report_checksum(self, *params: int, **kwargs) -> None:
        """
        DECRQCRA ("CSI Pid ; Pp ; Pt ; Pl ; Pb ; Pr * y"): the checksum
        of a rectangle of the screen.

        The answer is "DCS Pid ! ~ xxxx ST", four hex digits. The value
        is the negated sum of the characters in the rectangle. DEC's own
        terminals answer that, and a conformance suite reads the screen
        back this way, one cell at a time.

        Only the character of a cell counts. A DEC terminal adds bits
        for the attributes of the cell as well, and xterm does again
        since its patch 336, but the two disagree on which bits. Nothing
        reads them here, so the simpler rule stands until something
        does.

        A cell that holds nothing counts as a space. So the sum of one
        cell is never zero, and the answer is never "0000", which a
        caller cannot tell apart from an answer that never came.
        """
        pid = _param(params, 0)

        # Origin mode counts the corners from the margins, the same way
        # every other rectangle command counts them. A corner that is
        # not named is a margin.
        first_row, last_row = 0, self.lines - 1
        first_column, last_column = 0, self.columns - 1
        if PrivateMode.ORIGIN.flag in self.mode:
            if self.margins is not None:
                first_row, last_row = self.margins.top, self.margins.bottom
            if self.horizontal_margins is not None:
                first_column, last_column = self.horizontal_margins

        named_bottom = _param(params, 4)
        named_right = _param(params, 5)
        top, left = self._corner(
            _param(params, 2),
            _param(params, 3),
        )
        bottom = first_row + named_bottom - 1 if named_bottom else last_row
        right = first_column + named_right - 1 if named_right else last_column

        # A rectangle that ends before it starts is read the other way
        # round. The suite that drives this reads one cell at a time,
        # so an answer that never comes costs more than a wrong one.
        top, bottom = sorted((max(0, min(top, self.lines - 1)), max(0, min(bottom, self.lines - 1))))
        left, right = sorted((max(0, min(left, self.columns - 1)), max(0, min(right, self.columns - 1))))

        line_offset = self.line_offset
        total = 0
        for y in range(top, bottom + 1):
            row = self.data_buffer[y + line_offset]
            for x in range(left, right + 1):
                char = row[x].char
                total += ord(char[0]) if char else ord(" ")

        self.reply(ChecksumReport(pid, -total & 0xFFFF))

    def save_modes(self, *params: int) -> None:
        """
        XTSAVE ("CSI ? Pm s"): put private modes away.

        A program that wants to change a mode and give it back the way
        it found it saves it here first. It is the pair of XTRESTORE.
        A mode that a pane does not know is remembered as off, which is
        what a query of it answers.

        With no number it is kitty's form ("CSI ? s"): every mode of
        `SAVED_WITHOUT_NUMBERS`, into the same places.
        """
        if not params:
            for mode in SAVED_WITHOUT_NUMBERS:
                if isinstance(mode, AnsiMode):
                    self.saved_ansi_modes[mode] = mode in self.mode
                else:
                    self.saved_modes[mode] = mode.flag in self.mode
            return
        for number in params:
            mode = flag_of(number)
            self.saved_modes[number] = mode in self.mode

    def restore_modes(self, *params: int) -> None:
        """
        XTRESTORE ("CSI ? Pm r"): bring back what XTSAVE put away.

        A mode that was never saved is left as it is. xterm does the
        same: a restore of nothing changes nothing. With no number it
        brings back `SAVED_WITHOUT_NUMBERS`, as kitty does.

        The modes that go off go first. A reset of one mouse mode turns
        its group off, so the one that was saved goes on after.
        """
        ansi = {}
        if params:
            private = {number: self.saved_modes[number] for number in params if number in self.saved_modes}
        else:
            private = {
                mode.value: self.saved_modes[mode]
                for mode in SAVED_WITHOUT_NUMBERS
                if isinstance(mode, PrivateMode) and mode in self.saved_modes
            }
            ansi = {
                mode.value: self.saved_ansi_modes[mode]
                for mode in SAVED_WITHOUT_NUMBERS
                if isinstance(mode, AnsiMode) and mode in self.saved_ansi_modes
            }
        for on in (False, True):
            for number in [number for number, was in private.items() if was is on]:
                if number == PrivateMode.INBAND_RESIZE:
                    # kitty copies it with no report: a restore is no resize.
                    (self.mode.add if on else self.mode.discard)(PrivateMode.INBAND_RESIZE.flag)
                elif on:
                    self.set_mode(number, private=True)
                else:
                    self.reset_mode(number, private=True)
            for number in [number for number, was in ansi.items() if was is on]:
                (self.set_mode if on else self.reset_mode)(number)

    def report_device_attributes(self, *params: int, **kwargs) -> None:
        """
        Answer DA ("CSI c") and DA2 ("CSI > c").

        The two are different questions and they take different
        answers. DA asks what the terminal can do, and answers with a
        level and the list of extensions. DA2 asks what the terminal
        is, and answers with a type, a firmware version and a keyboard.

        A program reads the prefix to tell one answer from the other,
        so the two may not be confused. ptterm answered the DA2 shape
        to both, and a program asking DA read it as a DA2 reply.
        """
        private = kwargs.get("private")
        if private == ">":
            # The type, the firmware and the keyboard. The firmware is
            # the patch level of xterm that a pane follows, which is
            # how a program reads it: the number says which behaviours
            # it may count on.
            self.reply(DeviceAttributes(AttributesKind.SECONDARY, (XTERM_TYPE, XTERM_PATCH_LEVEL, 0)))
        elif not private and not (params and params[0]):
            self.reply(DeviceAttributes(AttributesKind.PRIMARY, (self.conformance_level, *DEVICE_EXTENSIONS)))

    def report_kitty_keyboard(self, *params, private=False) -> None:
        """
        Handle the ``CSI u`` sequences of the kitty keyboard protocol:
        push (``CSI > flags u``), pop (``CSI < number u``),
        set (``CSI = flags ; mode u``) and query (``CSI ? u``).

        Requires a ``pyte`` stream that passes the private marker (``>``,
        ``<`` or ``=``) through as the ``private`` keyword argument. With
        an unpatched ``pyte``, the sequences don't reach this method.
        """
        if private is True:
            # Query: reply with the flags that this pane really gets.
            # (Not the ones it asked for: see
            # `deliverable_kitty_keyboard_flags`.)
            self.reply(KeyboardFlagsReport(KeyboardFlag(self.deliverable_kitty_keyboard_flags)))

        elif private == ">":
            # Push. The flags default to none.
            self.kitty_flags_stack = pushed(self.kitty_flags_stack, _param(params, 0))

        elif private == "<":
            # Pop. The count defaults to one.
            self.kitty_flags_stack = popped(self.kitty_flags_stack, _param(params, 0, 1))

        elif private == "=":
            # Set. The mode defaults to setting the flags exactly.
            stack = with_flags_set(
                self.kitty_flags_stack,
                _param(params, 0),
                _param(params, 1, FlagsMode.SET_EXACTLY),
            )
            if stack is not None:
                self.kitty_flags_stack = stack

        else:
            # A plain "CSI u" carries no private marker, so it is not
            # part of the protocol at all. It is SCORC, the restore of
            # the SCO console, and xterm reads it that way.
            self.restore_cursor()

    # ------------------------------------------------------------------
    # The OSC sequences.
    #
    # `osc.py` says what each payload holds and holds the state that
    # goes with it. Three of them only the terminal of the user can
    # serve, and those go out to `osc_func`.

    def osc(self, code: str, param: str) -> None:
        """
        An OSC sequence other than the title and the icon name.

        A pane keeps its own colours. A program sets one and reads it
        back, and the answer is what the program set; the defaults
        answer until it sets anything. What the embedder draws with is
        a separate question, and the answer to it is that a pane does
        not paint the terminal of the user.

        A hyperlink ("OSC 8") belongs to the cells that follow it, so
        the screen keeps it and every cell carries it.

        A few sequences ask the terminal of the user for something that
        a pane cannot give: the clipboard, a desktop notification, the
        shape of the pointer. Those go to `osc_func`, and the embedder
        decides what reaches the user.

        Everything else is consumed. It must not raise: one sequence
        may not stop the pane.
        """
        if code == Osc.HYPERLINK:
            link = parse_hyperlink(param)
            if link is not None:
                link_id, target = link
                self.set_hyperlink(target, link_id)
        elif code == Osc.POINTER_SHAPE:
            self._set_pointer_shape(param)
        elif code == Osc.PALETTE_COLOR:
            self._reply_each(self.colors.read_indexed(code, param, 0))
        elif code == Osc.SPECIAL_COLOR:
            self._reply_each(self.colors.read_indexed(code, param, FIRST_SPECIAL_COLOR))
        elif code == Osc.RESET_PALETTE_COLOR:
            self.colors.reset_indexed(param, 0, len(self.color_base.palette))
        elif code == Osc.RESET_SPECIAL_COLOR:
            self.colors.reset_indexed(param, FIRST_SPECIAL_COLOR, len(SPECIAL_COLOR_NAMES))
        elif code in DYNAMIC_COLOR_CODES:
            self._reply_each(self.colors.read_dynamic(code, param))
        elif self._reset_code_of(code) in DYNAMIC_COLOR_CODES:
            self.colors.reset_dynamic(self._reset_code_of(code))
        elif code == Osc.TAB_COLOR:
            self.tab_color = tab_color_after(param, self.tab_color)
        elif code == Osc.KITTY_COLORS:
            answer = self.colors.answer_kitty(param)
            if answer is not None:
                self.reply(answer)
        elif code == Osc.PUSH_COLORS:
            self.push_colors()
        elif code == Osc.POP_COLORS:
            self.pop_colors()
        elif code == Osc.KITTY_CLIPBOARD:
            self._kitty_clipboard(param)
        elif code == Osc.TEXT_SIZE:
            try:
                size = TextSize.decode(param)
            except MalformedTextSize:
                return
            self.text_size(size)
        elif code == Osc.KITTY_DND:
            packet = self.kitty_dnd.take(param)
            if packet is not None and self.dnd_func is not None:
                self.dnd_func(packet)
        elif code == Osc.FILE_TRANSFER:
            if self.file_transfer_func is not None:
                try:
                    command = TransferCommand.decode(param)
                except MalformedTransfer:
                    return
                self.file_transfer_func(command)
        elif code == Osc.PROGRAM_STATUS:
            self._program_status(param)
        elif code in FORWARDED_OSC:
            if code == Osc.SHELL_INTEGRATION and param[:1] == "A":
                self.program_status.passed()
            if code == Osc.TERMINAL_EXTENSION:
                self._read_terminal_extension(param)
            self._forward_osc(code, param)

    def push_colors(self, *params: int, **kwargs) -> None:
        'XTPUSHCOLORS ("CSI Ps # P") and kitty\'s "OSC 30001": put the colours a program set away.'
        self.colors.push(_param(params, 0))

    def pop_colors(self, *params: int, **kwargs) -> None:
        'XTPOPCOLORS ("CSI Ps # Q") and kitty\'s "OSC 30101": bring them back.'
        self.colors.pop(_param(params, 0))

    def report_colors(self, *params: int, **kwargs) -> None:
        'XTREPORTCOLORS ("CSI # R"): "CSI top ; count # Q".'
        self.reply(CsiSequence(Csi.XTPOPCOLORS, self.colors.stack_report()))

    def _read_terminal_extension(self, param: str) -> None:
        "The subcommands of OSC 1337 that are the screen's own state."
        key, sign, value = param.partition("=")
        if param == CLEAR_SCROLLBACK:
            self.clear_history()
        elif key == CURSOR_SHAPE and sign and value in ITERM_CURSOR_SHAPES:
            blinking = self.cursor_style % 2 == 1
            self.set_cursor_style(ITERM_CURSOR_SHAPES[value] + (0 if blinking else 1))
        elif key == SET_COLORS and value.startswith("tab="):
            self.tab_color = tab_color_of_hex(value[4:]) or self.tab_color
        elif key == SET_COLORS and (xterm := set_colors_of(value)) is not None:
            self.osc(*xterm)
        elif param == REPORT_CELL_SIZE:
            # Points and the pixels in one, which a pane cannot tell
            # apart: a scale of one. Lillecarl/pyterm#785.
            self.reply(
                OscString(
                    Osc.TERMINAL_EXTENSION,
                    "%s=%.1f;%.1f;1.0" % (REPORT_CELL_SIZE, self.cell_height, self.cell_width),
                )
            )

    def _program_status(self, param: str) -> None:
        "One OSC 7501: the feature query, or a report the embedder hears of when it changed a record."
        if param == QUERY:
            self.reply(OscString(Osc.PROGRAM_STATUS, REPLY))
            return
        report = parse_report(param)
        if report is None:
            return
        version = self.program_status.version
        self.program_status.take(report)
        if self.program_status.version != version:
            self._forward_osc(Osc.PROGRAM_STATUS, param)

    def _kitty_clipboard(self, param: str) -> None:
        "One OSC 5522 packet: an error goes back now, a whole request to the embedder."
        taken = self.kitty_clipboard.take(param)
        if isinstance(taken, ClipboardPacket):
            self.reply(taken)
        elif taken is not None and self.clipboard_func is None:
            self.reply(answer_to(taken, ClipboardStatus.EPERM))
        elif taken is not None:
            self.clipboard_func(taken)

    def _reply_each(self, answers: Iterable[OscString]) -> None:
        """
        Answer a colour query with one sequence for each question.

        A program reads one answer for each question it asked, so two
        questions may not come back as one.
        """
        for answer in answers:
            self.reply(answer)

    @staticmethod
    def _reset_code_of(code: str) -> str:
        """
        The code that sets what `code` puts back, or the code itself
        when it sets nothing. "OSC 110" gives "10".
        """
        if not code.isdigit():
            return code
        return str(int(code) - DYNAMIC_COLOR_RESET_OFFSET)

    def _set_pointer_shape(self, param: str) -> None:
        """
        "OSC 22": the shape of the pointer over the pane.

        `PointerShapes` keeps the stack and reads the payload. What
        belongs here is the two things only a screen can do: answer a
        question, and tell the embedder to look again.
        """
        read = self.pointer_shapes.read(param)
        if read.answer is not None:
            self.reply(read.answer)
        if read.changed:
            self._forward_osc(Osc.POINTER_SHAPE, param)

    def _forward_osc(self, code: str, param: str) -> None:
        """
        Hand an OSC sequence to the embedding application.

        A clipboard query is not handed on. It reads what the user
        copied somewhere else, and a program in a pane has no claim on
        that. Writing the clipboard is handed on; reading it is not.
        """
        if code == Osc.CLIPBOARD and asks_for_the_clipboard(param):
            return
        self.osc_func(code, param)

    def set_color_base(self, base: ColorBase) -> None:
        """
        Say what colours a pane starts with, for an embedder that knows.

        The terminal of the user paints the palette that a program asks
        for by number, so a pane's answers ought to describe the same
        table. This is what an embedder that learned the theme of a
        client hands in. Lillecarl/pyterm#285.

        The colours that a program set stay: they are explicit asks,
        and a different base does not take them back. A reset does.
        """
        if base == self.color_base:
            return
        self.color_base = base
        self.colors.base = base
        self.surroundings_func(self.surroundings)

    def set_icon_name(self, param: str) -> None:
        '"OSC 0" and "OSC 1": the label of the icon.'
        self.titles.set_icon(param)

    def set_title(self, param: str) -> None:
        '"OSC 0" and "OSC 2": the title of the window.'
        self.titles.set_window(param)

    # ------------------------------------------------------------------
    # APC, DCS, and what the parser hands over with nowhere else to go.

    def apc(self, data: str) -> None:
        """
        APC string sequence (``ESC _ ... ST``).

        Kitty graphics protocol commands arrive here. They are parsed
        and their images and placements are stored; the pixel data is
        not rendered (the embedding application, e.g. the pymux
        multiplexer, decides how to display images).
        """
        if not data.startswith("G"):
            return  # Not the graphics protocol.

        reply = self.graphics.handle(data[1:], self)
        if reply is not None:
            self.reply(reply)

    def dcs(self, data: str) -> None:
        """
        DCS string sequence (``ESC P ... ST``).

        A sixel image arrives here. Its size is read and its payload
        stored in the graphics state, next to the images of the kitty
        graphics protocol, so that one renderer draws both. The
        renderer decodes it.

        A DECRQSS request ("DCS $ q <name> ST") also arrives here, and
        is answered. Every other DCS sequence is consumed without
        corrupting the screen content.
        """
        if data.startswith("$q"):
            self.report_setting(data[2:])
            return

        if data.startswith("+q"):
            self.report_capabilities(data[2:])
            return

        size = sixel_module.sixel_size(data)
        if size is None:
            return
        width, height = size
        self.graphics.add_sixel(width, height, data, self)

    def charset_default(self, *a, **kw):
        "Not implemented."

    def charset_utf8(self, *a, **kw):
        "Not implemented."

    def debug(self, *args, **kwargs):
        pass

    # ------------------------------------------------------------------
    # Laying the buffer out again at a new width. `reflow.py` holds the
    # arithmetic; this moves the cursor, `max_y` and the floors.

    def _first_row_to_lay_out(self, last: int) -> int:
        "The first row a reflow lays out again: `reflow.first_row_to_lay_out`."
        wanted = min(self.line_offset, self.pt_cursor_position.y)
        return first_row_to_lay_out(self.page.data_buffer, last, wanted, self.lines, self.history_floor)

    def _clip(self) -> None:
        """
        Cut the alternate screen down, instead of laying it out again.

        **The alternate screen does not reflow.** It is the screen a
        full-screen program owns and redraws, and a resize is the
        signal that tells it to. So the cells that no longer fit are
        taken off and nothing moves.

        Five of the seven judges of `ptterm/tests/panel.py` do exactly
        this -- alacritty, Ghostty, kitty, WezTerm and xterm.js all show
        the screen cut down, with nothing re-wrapped.
        Lillecarl/pyterm#194.

        **kitty is the one to read, because kitty changed to it.** Its
        `resize_screen_buffer_without_rewrap` in `kitty/resize.c` is
        used for the alternate buffer alone, while the primary one goes
        through `resize_screen_buffers` and rewraps. Commit 6db24b66f,
        on 2025-11-26, added it: "Dont rewrap text in the alternate
        screen buffer. Avoids flicker during live resize with no
        resize_debounce_time." The report behind it is discussion 9142,
        which says the case plainly: "Fullscreen apps are generally
        left to do wrapping themselves, and if they don't update fast
        enough during live resizing the screen is simply clipped."

        So this is not five emulators that happen to agree. It is one
        that reflowed, was told it was alone in doing so, and stopped.
        pyte was where kitty was before that commit.

        libvterm still reflows, and that is not its opinion: reflow is
        one flag on the whole screen (`screen->reflow` in `src/screen.c`),
        `resize_buffer` is called for both buffers with it, and nothing
        in the library asks about the alternate screen. It is on here
        because `vterm_oracle.py` calls `vterm_screen_enable_reflow`.

        Reflowing is also what let the screen hold more rows than it
        can show. The pane drew the last screenful and copy mode read
        the whole buffer, so the two disagreed about what was on
        screen. A screen that never grows past itself cannot do that.

        The cost is real: a program that does not redraw loses what was
        clipped. That is the trade all five make, and the alternate
        screen is where it is right, because a program there gets
        SIGWINCH and owns the redraw. kitty's reason adds a second one:
        a reflow on every step of a live resize is work that shows.

        The height needs nothing here. `line_offset` is the last
        `lines` rows up to `max_y`, so a shorter screen keeps the
        bottom of itself already, which is what six of the seven judges
        do. kitty keeps the top instead, and that looks incidental
        rather than argued: the loop in the function above copies rows
        `0` upward, and its commit is about rewrapping and says nothing
        about which end to keep.
        """
        data_buffer = self.page.data_buffer
        width = self.columns

        # **The alternate screen keeps nothing above itself**, the way
        # Lillecarl/pyterm#134 says. A row that a shorter screen leaves
        # behind is not scrollback, because no scrollback reaches this
        # screen: it is a row nobody can read.
        line_offset = self.line_offset
        for row in [row for row in data_buffer if row < line_offset]:
            data_buffer.pop(row, None)
            self._forget(row)
        self.history_floor = max(self.history_floor, line_offset)

        # **Every row is a line of its own now.** A clip that left the
        # wrap marks would leave a run of rows that is still one logical
        # line, and a reader that lays a line out again -- copy mode
        # does -- would make more rows out of it than the screen has.
        # That is the very fault this fixes, so the mark has to go with
        # the reflow.
        self._forget_the_wrap_marks(list(data_buffer))

        # The cells past the last column. They are dropped and not kept
        # aside: a later widening leaves blanks, which is what a screen
        # that was cut down holds.
        for row in data_buffer.values():
            for column in [column for column in row if column >= width]:
                row.pop(column, None)

        # Nothing was laid out again, so no row below the screen is at
        # this width. The floor is the screen itself.
        self.reflow_floor = line_offset

        self.ensure_bounds()

        # Every row a reader holds may have lost cells, and no row moved
        # to say so.
        self.touch_everything()

    def _reflow(self, bottom: int) -> None:
        """
        Reflow the screen using the given width.

        `bottom` is the last row of the screen the buffer was written
        into. A resize reads it before it changes the height, because
        `reflow.highest_row_held` starts its search there.
        """
        width = self.columns

        data_buffer = self.page.data_buffer
        cursor_position = self.pt_cursor_position
        cy, cx = (cursor_position.y, cursor_position.x)

        # A screen that nobody has written on has nothing to lay out,
        # and the cursor still stays on it: a scroll raises `max_y` with
        # no row written, so a new height can move the top past it.
        if not data_buffer:
            cursor_position.y = max(cursor_position.y, self.line_offset)
            return

        # The character the cursor stands on, for the check at the end.
        #
        # **The read goes through `.get`**: the buffer makes a row for
        # a number nobody wrote, and a row made here is a row the
        # reflow then lays out. A row no longer makes a cell, which is
        # what gave a line a run of blanks nobody wrote before
        # Lillecarl/pyterm#229. Lillecarl/pyterm#145.
        #
        # **Only a character a program wrote counts.** The trim below
        # takes the blanks an erase left off the end of a line, so a
        # cursor standing on one has nothing to keep: it ends up past
        # the end of the line, which is where it was.
        row = data_buffer.get(cursor_position.y)
        cell = None if row is None else row.get(cursor_position.x)
        cursor_character = cell.char if isinstance(cell, WrittenCell) else None

        # Unwrap the rows that have to be laid out again into the lines
        # a program wrote. That is the screen and the lines that reach
        # it, and never the whole history: the cost of a reflow is the
        # size of the screen and not the depth of the scrollback.
        last = highest_row_held(data_buffer, bottom, self.lines)

        # The cursor stands inside the range whether it stands on a
        # character or not. A cursor on a row nobody wrote is a cursor
        # the unwrapping never sees, and it would keep the numbers it
        # had while every row around it took new ones.
        if cursor_position.y > last:
            last = cursor_position.y

        offset = self._first_row_to_lay_out(last)
        all_lines, found = self.page.unwrap(offset, last, cursor=(cy, cx))
        if found is not None:
            cy, cx = found
        highest, new_cursor_position = lay_out(data_buffer, all_lines, offset, last, width, (cy, cx))
        if new_cursor_position is not None:
            cy, cx = new_cursor_position

        # A reflow puts the characters of the rows it read somewhere
        # else, so the rows a reader holds and the rows that take their
        # numbers are both new. It says so about every row rather than
        # about the ones it moved, because saying so costs one number
        # either way and a reader that draws again is never wrong.
        self.touch_everything()

        #: The lowest row that is laid out at the width the screen has
        #: now. Everything under it kept the width it was written at,
        #: which no reader of the history minds. `unscroll` is the one
        #: thing that brings such a row back onto the screen.
        self.reflow_floor = offset

        cursor_position.y, cursor_position.x = cy, cx
        self.pt_cursor_position = cursor_position

        # If everything goes well, the cursor should still be on the same
        # character. A cursor that stood on no character has none to keep,
        # and `.get` asks without making one.
        row = data_buffer.get(cursor_position.y)
        cell = None if row is None else row.get(cursor_position.x)
        if cursor_character is not None and cursor_character != (None if cell is None else cell.char):
            # FIXME:
            message = f"Reflow failed: {cursor_character!r} {cell!r}"
            raise Exception(message)

        # **The content says how far the buffer reaches.** The screen
        # is the last `lines` rows of it, and everything above them is
        # scrollback. A narrowing makes the content taller, so more of
        # it becomes scrollback, and nothing is left where no reader of
        # the screen can go.
        #
        # It used to hold `max_y` down to the cursor instead, which
        # left the rows above it in the buffer for nothing to draw:
        # six lines of "E" narrowed from ten columns to four gave
        # eighteen rows and a screen that reached six of them.
        # Lillecarl/pyterm#148.
        #
        # The cursor is on the screen, so the screen reaches it. It can
        # stand past the last cell of the last line and so on a row
        # that holds none, which no longer exists now that a reflow
        # does not make one for it. Lillecarl/pyterm#145.
        self.max_y = max(highest, cursor_position.y)

        # The cursor stands on the character it stood on, and that
        # character can have gone above the screen. libvterm puts the
        # cursor at the top of the screen then, and says why in
        # `src/screen.c`: "cursor would have moved entirely off the top
        # of the screen; lets just place it at the top-left".
        line_offset = self.line_offset
        if cursor_position.y < line_offset:
            cursor_position.y = line_offset

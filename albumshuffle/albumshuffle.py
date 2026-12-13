"""Album Shuffle 2.0-test4: a native source, never a generated playlist."""
import json
import logging
import os
import random
import tempfile
import time
import importlib.util
from pathlib import Path
from urllib.parse import urlparse, unquote
from collections import defaultdict
import cairo
from gi.repository import GObject, Gio, GLib, Gtk, Gdk, GdkPixbuf, Peas, PeasGtk, RB

LOG = logging.getLogger('rhythmbox-album-shuffle')
VERSION = '2.0-test4'
PLAYLIST_NAME = 'Continuous Album Shuffle'
QUEUE_NAME = 'Album Shuffle Queue'
CONFIG_FILE = os.path.join(GLib.get_user_config_dir(), 'rhythmbox', 'albumshuffle.json')
STATE = Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state') / 'rhythmbox-shuffle-state'
STATE_FILE = STATE / 'album-queue-v2.json'
QUEUE_PREFS = Path(GLib.get_user_config_dir()) / 'rhythmbox' / 'albumshuffle-queue-view.json'
SESSION_PENDING = STATE.parent / 'rhythmbox-session-restore' / 'pending-resume.json'
_spec = importlib.util.spec_from_file_location('albumshuffle_groupdeck', Path(__file__).with_name('groupdeck.py'))
_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_module)
GroupDeck = _module.GroupDeck
_SOURCE_TYPE = None
_ORDER_TYPE = None

def read_include_unknown():
    """Include unknown-album tracks by default; preserve explicit user choice."""
    try:
        with open(CONFIG_FILE, encoding='utf-8') as stream:
            setting = json.load(stream)
        value = setting.get('include_unknown_albums', True)
        if isinstance(value, bool):
            return value
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return True


def save_include_unknown(value):
    """Persist the preference atomically so it survives Rhythmbox restarts."""
    directory = os.path.dirname(CONFIG_FILE)
    temp_path = None
    try:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        with tempfile.NamedTemporaryFile(
                mode='w', encoding='utf-8', dir=directory,
                prefix='.albumshuffle-', delete=False) as stream:
            temp_path = stream.name
            json.dump({'include_unknown_albums': bool(value)}, stream, indent=2)
            stream.write('\n')
        os.replace(temp_path, CONFIG_FILE)
    except OSError:
        LOG.exception('Album Shuffle: unable to save unknown-album preference')
    finally:
        if temp_path is not None:
            try:
                os.unlink(temp_path)
            except FileNotFoundError:
                pass
            except OSError:
                LOG.debug('Album Shuffle: could not remove temporary settings file',
                          exc_info=True)


def group_albums(entries, include_unknown=True):
    """Group tagged albums normally; optionally use folders for unknown albums.

    Keep the existing two-field keys for tagged albums, so saved shuffle
    sessions remain compatible. Unknown-album groups use a distinct three-field
    key, which cannot collide with any regular album.
    """
    grouped = defaultdict(list)
    for entry in entries:
        album = (entry.get_string(RB.RhythmDBPropType.ALBUM) or '').strip()
        if not album or album.casefold() in ('unknown', 'unknown album'):
            if not include_unknown:
                continue
            uri = entry.get_string(RB.RhythmDBPropType.LOCATION) or ''
            if not uri:
                LOG.warning('Album Shuffle: skipping an unknown-album track with no location')
                continue
            try:
                file = Gio.File.new_for_uri(uri)
                parent = file.get_parent()
                folder_uri = parent.get_uri() if parent is not None else uri
            except (GLib.Error, ValueError, TypeError):
                # Retain the track as an individual group if its parent URI
                # could not be interpreted; never collapse unrelated tracks.
                folder_uri = uri
            key = ('__unknown_album_folder__', folder_uri, '')
        else:
            album_artist = (entry.get_string(RB.RhythmDBPropType.ALBUM_ARTIST) or '').strip()
            key = (album_artist.casefold(), album.casefold())
        grouped[key].append(entry)
    for tracks in grouped.values():
        tracks.sort(key=lambda e: (
            int(e.get_ulong(RB.RhythmDBPropType.DISC_NUMBER)),
            int(e.get_ulong(RB.RhythmDBPropType.TRACK_NUMBER)),
            (e.get_string(RB.RhythmDBPropType.LOCATION) or '')))
    return grouped



def read_json(path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        LOG.exception('Cannot read %s', path)
        return None


def write_json(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as stream:
            temp = Path(stream.name)
            json.dump(value, stream, ensure_ascii=False, separators=(',', ':'))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def uri(entry):
    return entry.get_string(RB.RhythmDBPropType.LOCATION) if entry is not None else None


def encode_key(key):
    return json.dumps(key, ensure_ascii=False, separators=(',', ':'))


def folder_path(folder_uri):
    parsed = urlparse(folder_uri)
    if parsed.scheme == 'file':
        path = unquote(parsed.path) or '/'
        return ('//' + parsed.netloc + path) if parsed.netloc and parsed.netloc != 'localhost' else path
    return unquote(folder_uri)


def native_types():
    global _SOURCE_TYPE, _ORDER_TYPE
    if _SOURCE_TYPE is not None:
        return _SOURCE_TYPE, _ORDER_TYPE
    required = ('get_next', 'go_next', 'has_next', 'get_previous', 'go_previous',
                'has_previous', 'playing_entry_removed', 'playing_source_changed', 'query_model_changed')
    if not hasattr(RB, 'PlayOrder') or any(not hasattr(RB.PlayOrder, 'do_' + v) for v in required):
        raise RuntimeError('Rhythmbox does not expose the required play-order virtual methods')

    class AlbumQueueOrder(RB.PlayOrder):
        __gtype_name__ = 'RbAlbumQueueOrderV2'
        controller = None

        def _candidate(self, previous=False):
            return self.controller.candidate(previous) if self.controller else None

        def _entry(self, previous=False):
            try:
                c = self._candidate(previous)
                return self.controller.lookup(c[2]) if c else None
            except Exception:
                LOG.exception('Album Queue lookup')
                return None

        def do_get_next(self):
            return self._entry()

        def do_get_previous(self):
            return self._entry(True)

        def _go(self, previous=False):
            try:
                c = self._candidate(previous)
                entry = self.controller.lookup(c[2]) if c else None
                if entry is not None:
                    self.controller.intent = c
                    self.set_playing_entry(entry)
            except Exception:
                LOG.exception('Album Queue navigation')

        def do_go_next(self):
            self._go()

        def do_go_previous(self):
            self._go(True)

        def do_has_next(self):
            return bool(self._entry())

        def do_has_previous(self):
            return bool(self._entry(True))

        def do_playing_entry_removed(self, entry):
            pass

        def do_query_model_changed(self):
            pass

        def do_playing_source_changed(self):
            pass

    class AlbumQueueSource(RB.Source):
        __gtype_name__ = 'RbAlbumQueueSourceV2'
        order = None

        @GObject.Property(type=RB.PlayOrder, flags=GObject.ParamFlags.READABLE)
        def play_order(self):
            return self.order

    _SOURCE_TYPE, _ORDER_TYPE = AlbumQueueSource, AlbumQueueOrder
    return _SOURCE_TYPE, _ORDER_TYPE


class ContinuousAlbumShuffle(GObject.Object, Peas.Activatable, PeasGtk.Configurable):
    __gtype_name__ = 'ContinuousAlbumShufflePlugin'
    object = GObject.Property(type=GObject.Object)

    def __init__(self):
        super().__init__()
        self.shell = self.player = self.db = self.app = None
        self.page = self.order = self.view = self.model = None
        self.deck = self.intent = self.pending = None
        self.position = 0
        self.last_source = None
        self.connections = []
        self.actions = []
        self.timer = self.transition_timer = self.follow_timer = None
        self.dialog = None
        self.active = False
        self.last_save = None
        self.last_save_time = 0
        self.legacy_warning = ''
        self.button = self.button_container = self.button_wrapper = self.button_fallback_row = None

    def do_create_configure_widget(self):
        """Displayed by Rhythmbox Preferences -> Plugins -> Configure."""
        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=9)
        panel.set_border_width(12)

        heading = Gtk.Label(label='Tracks without an album name')
        heading.set_xalign(0)
        panel.pack_start(heading, False, False, 0)

        include = Gtk.CheckButton.new_with_label(
            'Include tracks with blank or Unknown Album tags')
        include.set_active(read_include_unknown())
        panel.pack_start(include, False, False, 0)

        explanation = Gtk.Label(label=(
            'Blank Album tags can be intentional. When enabled, tracks without a named album are grouped '
            'by their containing folder and included in the complete '
            'shuffle queue. Tagged albums continue to be grouped '
            'normally. When disabled, those tracks are excluded.'))
        explanation.set_xalign(0)
        explanation.set_line_wrap(True)
        explanation.set_max_width_chars(62)
        panel.pack_start(explanation, False, False, 0)

        note = Gtk.Label(label=(
            'Saved immediately; the choice takes effect on the next '
            'New Shuffle, not in an existing queue.'))
        note.set_xalign(0)
        note.set_line_wrap(True)
        note.set_max_width_chars(62)
        panel.pack_start(note, False, False, 4)

        include.connect('toggled', lambda button: save_include_unknown(button.get_active()))
        panel.show_all()
        return panel


    def _find_shuffle_button(self, widget):
        try:
            if isinstance(widget, Gtk.Button):
                action_name = widget.get_action_name() if isinstance(widget, Gtk.Actionable) else None
                tooltip = (widget.get_tooltip_text() or '').lower()
                widget_name = (widget.get_name() or '').lower()
                if action_name in ('app.play-shuffle', 'app.play-shuffle(true)', 'app.play-shuffle(false)'):
                    return widget
                if 'shuffle' in tooltip or 'shuffle' in widget_name:
                    return widget
            if isinstance(widget, Gtk.Container):
                for child in widget.get_children():
                    found = self._find_shuffle_button(child)
                    if found is not None:
                        return found
        except Exception:
            LOG.exception('Album Shuffle: inspecting GTK control hierarchy')
        return None

    def _shuffle_icon_size(self, shuffle_button):
        def find_image(widget):
            if isinstance(widget, Gtk.Image):
                return widget
            if isinstance(widget, Gtk.Container):
                for child in widget.get_children():
                    result = find_image(child)
                    if result is not None:
                        return result
            return None

        icon = find_image(shuffle_button) if shuffle_button is not None else None
        if icon is not None:
            pixels = icon.get_pixel_size()
            if pixels > 0:
                return pixels
            try:
                ok, width, height = Gtk.icon_size_lookup(icon.get_icon_size())
                if ok and width > 0:
                    return width
            except Exception:
                pass
            width = icon.get_allocated_width()
            if width > 1:
                return width
        return 20

    def _draw_cd_overlay(self, area, cr):
        import math
        alloc = area.get_allocation()
        size = min(alloc.width, alloc.height)
        if size <= 1:
            return False
        fg = area.get_style_context().get_color(area.get_style_context().get_state())
        dark = (fg.red, fg.green, fg.blue)
        cx, cy, radius = size * 0.71, size * 0.78, size * 0.285
        cr.set_operator(cairo.OPERATOR_CLEAR)
        cr.arc(cx, cy, radius + size * 0.055, 0, 2 * math.pi)
        cr.fill()
        cr.set_operator(cairo.OPERATOR_OVER)
        cr.set_source_rgb(*dark)
        cr.arc(cx, cy, radius, 0, 2 * math.pi)
        cr.fill()
        cr.set_operator(cairo.OPERATOR_CLEAR)
        cr.arc(cx, cy, radius * 0.52, 0, 2 * math.pi)
        cr.fill()
        cr.set_operator(cairo.OPERATOR_OVER)
        cr.set_source_rgb(*dark)
        cr.arc(cx, cy, radius * 0.21, 0, 2 * math.pi)
        cr.fill()
        return False

    def _draw_combined_icon(self, area, cr, icon_size):
        import os
        theme = Gtk.IconTheme.get_default()
        pixbuf = None
        for name in ('media-playlist-shuffle-symbolic', 'media-playlist-shuffle'):
            if not theme.has_icon(name):
                continue
            try:
                info = theme.lookup_icon(name, icon_size, Gtk.IconLookupFlags.FORCE_SIZE)
                if info is None:
                    continue
                pixbuf, _symbolic = info.load_symbolic_for_context(area.get_style_context())
                break
            except GLib.Error:
                continue
        if pixbuf is None:
            try:
                pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(
                    os.path.join(os.path.dirname(__file__), 'album-shuffle.svg'),
                    icon_size, icon_size, True)
            except GLib.Error:
                return False
        alloc = area.get_allocation()
        x = max(0, (alloc.width - pixbuf.get_width()) / 2)
        y = max(0, (alloc.height - pixbuf.get_height()) / 2)
        cr.push_group()
        Gdk.cairo_set_source_pixbuf(cr, pixbuf, x, y)
        cr.paint()
        self._draw_cd_overlay(area, cr)
        cr.pop_group_to_source()
        cr.paint()
        return False

    def _make_icon_button(self, shuffle_button=None):
        button = Gtk.Button()
        if isinstance(shuffle_button, Gtk.Button):
            button.set_relief(shuffle_button.get_relief())
        button.get_style_context().add_class('image-button')
        if isinstance(shuffle_button, Gtk.Button) and shuffle_button.get_style_context().has_class('raised'):
            button.get_style_context().add_class('raised')
        button.set_tooltip_text('Shuffle Albums — resume saved shuffle or start a new one')
        icon_size = self._shuffle_icon_size(shuffle_button)
        canvas = Gtk.DrawingArea()
        canvas.set_size_request(icon_size, icon_size)
        canvas.connect('draw', self._draw_combined_icon, icon_size)
        canvas.connect('style-updated', lambda widget: widget.queue_draw())
        canvas.connect('state-flags-changed', lambda widget, old_flags: widget.queue_draw())
        Gtk.IconTheme.get_default().connect('changed', lambda theme: canvas.queue_draw())
        button.add(canvas)
        button.connect('clicked', self.toolbar_play)
        return button

    def _install_button(self):
        try:
            window = self.object.props.window
            shuffle_button = self._find_shuffle_button(window)
            button = self._make_icon_button(shuffle_button)
            if shuffle_button is not None:
                parent = shuffle_button.get_parent()
                if isinstance(parent, Gtk.Box):
                    children = parent.get_children()
                    position = children.index(shuffle_button) + 1
                    parent.pack_start(button, False, False, 0)
                    parent.reorder_child(button, position)
                    self.button_container = parent
                    self.button = button
                    button.show_all()
                    LOG.warning('Album Shuffle: inserted immediately after Shuffle')
                    return
                if isinstance(parent, Gtk.Toolbar) and isinstance(shuffle_button, Gtk.ToolItem):
                    item = Gtk.ToolItem()
                    item.add(button)
                    parent.insert(item, parent.get_item_index(shuffle_button) + 1)
                    self.button_container = parent
                    self.button_wrapper = item
                    self.button = button
                    item.show_all()
                    LOG.warning('Album Shuffle: inserted GTK tool item after Shuffle')
                    return
                LOG.warning('Album Shuffle: shuffle control has unsupported parent %s', type(parent).__name__)
            else:
                LOG.warning('Album Shuffle: shuffle control not located; using fallback')
            titlebar = window.get_titlebar()
            if isinstance(titlebar, Gtk.HeaderBar):
                titlebar.pack_end(button)
                self.button_container = titlebar
            else:
                child = window.get_child()
                if not isinstance(child, Gtk.Box):
                    button.destroy()
                    LOG.warning('Album Shuffle: no suitable fallback location; Tools menu remains available')
                    return
                row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                row.set_margin_start(8)
                row.set_margin_end(8)
                row.pack_end(button, False, False, 0)
                child.pack_start(row, False, False, 0)
                child.reorder_child(row, 0)
                self.button_container = row
                self.button_fallback_row = row
            self.button = button
            button.show_all()
            if self.button_container is not titlebar:
                self.button_container.show_all()
        except Exception:
            LOG.exception('Album Shuffle: unable to attach button; Tools menu still available')

    def _remove_button(self):
        if self.button is None:
            return
        try:
            if self.button_wrapper is not None:
                self.button_wrapper.destroy()
            elif self.button_container is not None:
                parent = self.button.get_parent()
                if parent is not None:
                    parent.remove(self.button)
                if getattr(self, 'button_fallback_row', None) is not None:
                    self.button_fallback_row.destroy()
                    self.button_fallback_row = None
        except Exception:
            LOG.exception('Album Shuffle: removing button')
        self.button = None
        self.button_container = None
        self.button_wrapper = None


    def connect(self, obj, signal, handler):
        self.connections.append((obj, obj.connect(signal, handler)))

    def add_action(self, name, label, callback):
        action = Gio.SimpleAction.new(name, None)
        action.connect('activate', callback)
        self.app.add_action(action)
        self.app.add_plugin_menu_item('tools', name, Gio.MenuItem.new(label, 'app.' + name))
        self.actions.append(name)

    def do_activate(self):
        self.shell = self.object
        self.player = self.shell.props.shell_player
        self.db = self.shell.props.db
        self.app = Gio.Application.get_default()
        self.last_source = self.shell.props.library_source
        try:
            source_type, order_type = native_types()
            parent = RB.DisplayPageGroup.get_by_id('library')
            if parent is None:
                raise RuntimeError('Library group unavailable')
            page = GObject.new(source_type, shell=self.shell, name=QUEUE_NAME,
                               plugin=self, visibility=True,
                               entry_type=self.shell.props.library_source.props.entry_type)
            order = GObject.new(order_type, player=self.player)
            order.controller = self
            page.order = order
            # Verify the C-visible property before registering the source.
            if page.get_property('play-order') != order:
                raise RuntimeError('Source-specific play order is not exposed')
            self.model = RB.RhythmDBQueryModel.new_empty(self.db)
            page.props.query_model = self.model
            page.set_orientation(Gtk.Orientation.VERTICAL)
            page.set_icon_name('media-optical-symbolic')
            self.page, self.order = page, order
            self.view = QueueView(self)
            page.pack_start(self.view.widget, True, True, 0)
            self.shell.append_display_page(page, parent)
            page.show_all()
            self.active = True
            self.load()
            self.add_action('album-shuffle-start', 'View Album Shuffle Queue', self.open_queue)
            self.add_action('album-shuffle-resume', 'Resume Album Shuffle', lambda *_: self.resume())
            self.connect(self.shell, 'notify::selected-page', self.selected_changed)
            self.connect(self.player, 'playing-song-changed', self.song_changed)
            self.connect(self.player, 'elapsed-changed', self.elapsed)
            self.connect(self.player, 'playing-source-changed', self.departure)
            self.connect(self.player, 'notify::playing-from-queue', self.departure)
            self.connect(self.player, 'playing-changed', self.departure)
            self.connect(self.shell.props.window, 'hide', self.departure)
            self.timer = GLib.timeout_add_seconds(2, self.tick)
            self._install_button()
            LOG.warning('Album Shuffle %s activated', VERSION)
        except Exception:
            LOG.exception('Album Shuffle native source registration failed')
            self.do_deactivate()

    def is_selection(self, source):
        if source == self.shell.props.library_source:
            return True
        return bool(source is not None and isinstance(source, RB.Source)
                    and source.props.name not in (PLAYLIST_NAME, 'Continuous Folder Shuffle')
                    and any(source == p for p in self.shell.props.playlist_manager.get_playlists()))

    def selected_changed(self, *_):
        selected = self.shell.props.selected_page
        if self.is_selection(selected):
            self.last_source = selected
        if selected == self.page:
            self.refresh(True)
        elif selected == self.shell.props.library_source:
            self.follow_music()

    def toolbar_play(self, *_):
        """Resume without changing the visible page or replacing an existing deck."""
        if not self.active or self.pending or self.dialog is not None:
            return
        if self.deck is None:
            self.try_migration()
        if self.deck is not None:
            self.resume()
            return
        # An unresolved legacy or damaged saved session requires an explicit
        # New Shuffle; never silently replace it via the toolbar.
        if self.legacy_warning or STATE_FILE.exists():
            self.open_queue()
            return
        selected = self.shell.props.selected_page
        if not self.is_selection(selected):
            self.open_queue()
            return
        self.last_source = selected
        self.replace('new')

    def open_queue(self, *_):
        if not self.active:
            return
        self.selected_changed()
        self.shell.props.display_page_tree.select(self.page)
        self.refresh(True)

    def lookup(self, u):
        return self.db.entry_lookup_by_location(u) if u else None

    def owns(self):
        return bool(self.page is not None and self.player.get_playing_source() == self.page
                    and not self.player.get_property('playing-from-queue'))

    def playing(self):
        state = self.player.get_playing()
        return bool(state[-1] if isinstance(state, tuple) else state)

    def playing_time(self):
        value = self.player.get_playing_time()
        if isinstance(value, tuple):
            return max(0, int(value[-1])) if value[0] else None
        return max(0, int(value))

    def session_playing(self):
        return bool(self.deck and self.owns() and self.deck.current and
                    uri(self.player.get_playing_entry()) == self.deck.current)

    def candidate(self, previous=False):
        if not self.active or not self.deck or self.pending:
            return None
        current = self.player.get_playing_entry()
        if current is not None and not self.owns() and not self.player.get_property('playing-from-queue'):
            return None  # viewing a suspended queue is not consent to switch playback
        if not previous and current is None and self.deck.current:
            return self.deck.candidate(self.lookup, resume=True) if self.lookup(self.deck.current) else None
        return self.deck.candidate(self.lookup, previous=previous)

    def load(self):
        saved = read_json(STATE_FILE)
        if saved:
            try:
                self.deck = GroupDeck.restore(saved['deck'])
                self.position = max(0, int(saved.get('position', 0)))
            except (KeyError, ValueError, TypeError):
                self.legacy_warning = 'Invalid 2.0 state; original file preserved. Start a new shuffle explicitly.'
                LOG.exception('Invalid saved Album Shuffle queue')
            return
        self.try_migration()

    def try_migration(self):
        if self.deck is not None or STATE_FILE.exists():
            return
        manifest = read_json(STATE / 'album-groups.json')
        progress = read_json(STATE / 'album-progress.json')
        bookmark = read_json(STATE / 'album-bookmark.json')
        if not all(isinstance(x, dict) for x in (manifest, progress, bookmark)):
            return
        try:
            gen = manifest['generation']
            if progress['generation'] != gen or bookmark['generation'] != gen:
                raise ValueError('legacy generation mismatch')
            groups = {encode_key(g['key']): g['uris'] for g in manifest['groups']}
            owner = {u: k for k, tracks in groups.items() for u in tracks}
            old = next((p for p in self.shell.props.playlist_manager.get_playlists()
                        if p.props.name == progress.get('playlist', PLAYLIST_NAME)), None)
            if old is None or old.props.base_query_model is None:
                raise ValueError('waiting for legacy playlist')
            sequence = [uri(row[0]) for row in old.props.base_query_model]
            # Legacy repeated cycles and truncated rows are ambiguous. Do not
            # guess an order or modify either the old playlist or state.
            pending = [encode_key(k) for k in progress.get('deck', [])]
            scheduled = list(dict.fromkeys(owner[u] for u in sequence))
            order = scheduled + pending
            if len(order) != len(groups) or set(order) != set(groups):
                raise ValueError('legacy cycle is incomplete or ambiguous')
            expected = [u for k in scheduled for u in groups[k]]
            if sequence != expected:
                raise ValueError('legacy playlist order is incomplete or spans multiple cycles')
            index = bookmark['index']
            if not isinstance(index, int) or not 0 <= index < len(sequence) or sequence[index] != bookmark['uri']:
                raise ValueError('legacy bookmark is not aligned with playlist')
            history = sequence[:index + 1]
            self.deck = GroupDeck(progress.get('source', 'Music'), groups, order=order,
                                  history=history, cursor=index)
            self.position = max(0, int(bookmark.get('position', 0)))
            self.save(True)
            self.legacy_warning = 'Legacy session imported. Old playlist retained for rollback.'
            LOG.warning('Imported legacy Album Shuffle without modifying original files')
        except (KeyError, ValueError, TypeError, AttributeError):
            self.legacy_warning = 'Legacy session not yet imported. Original playlist and bookmarks are preserved.'

    def save(self, force=False):
        if not self.deck or self.pending:
            return
        marker = (self.deck.generation, self.deck.current, self.deck.cursor, self.position)
        if not force and (marker == self.last_save or time.monotonic() - self.last_save_time < 10):
            return
        try:
            write_json(STATE_FILE, {'deck': self.deck.serialize(), 'position': self.position})
            self.last_save, self.last_save_time = marker, time.monotonic()
        except OSError:
            LOG.exception('Unable to save Album Shuffle queue')

    def session_restore_pending(self):
        if not self.deck or not self.deck.current:
            return False
        pending = read_json(SESSION_PENDING) or {}
        return pending.get('pid') == os.getpid() and pending.get('uri') == self.deck.current

    def elapsed(self, _player, seconds):
        if not self.pending and self.session_playing() and not self.session_restore_pending():
            self.position = max(0, int(seconds))

    def departure(self, *_):
        if self.pending:
            return
        if self.session_playing() and not self.session_restore_pending():
            try:
                value = self.playing_time()
                if value is not None:
                    self.position = value
            except Exception:
                pass
        self.save(True)
        self.refresh()

    def tick(self):
        if not self.active:
            return GLib.SOURCE_REMOVE
        if not self.deck:
            self.try_migration()
        if self.session_playing() and not self.pending and not self.session_restore_pending():
            try:
                value = self.playing_time()
                if value is not None:
                    self.position = value
            except Exception:
                pass
        self.save()
        self.refresh()
        return GLib.SOURCE_CONTINUE

    def song_changed(self, _player, entry):
        if not self.active:
            return
        if not self.owns() or entry is None:
            self.save(True)
            self.refresh()
            return
        u = uri(entry)
        if self.pending:
            return  # verified by transition timer, including same-stream starts
        if not self.deck:
            return
        intent, self.intent = self.intent, None
        if intent and self.deck.commit(intent, u):
            if not self.session_restore_pending():
                self.position = 0
            self.save(True)
        elif u != self.deck.current:
            # Do not advance history for unrelated or unverified native play.
            LOG.warning('Album Queue ignored unrequested entry')
        self.refresh(True)
        self.follow_music()

    def follow_music(self):
        if self.follow_timer is not None:
            GLib.source_remove(self.follow_timer)
        def follow():
            self.follow_timer = None
            if self.active and self.session_playing() and self.shell.props.selected_page == self.shell.props.library_source:
                try:
                    entry = self.player.get_playing_entry()
                    view = self.shell.props.library_source.get_entry_view()
                    if view is not None and view.get_entry_contained(entry):
                        view.select_none()
                        view.select_entry(entry)
                        view.scroll_to_entry(entry)
                except Exception:
                    LOG.exception('Album Shuffle follow')
            return GLib.SOURCE_REMOVE
        self.follow_timer = GLib.idle_add(follow)

    def message(self, title, detail):
        dlg = Gtk.MessageDialog(transient_for=self.shell.props.window, modal=True,
                                message_type=Gtk.MessageType.WARNING,
                                buttons=Gtk.ButtonsType.OK, text=title)
        dlg.format_secondary_text(detail)
        dlg.connect('response', lambda d, *_: d.destroy())
        dlg.show_all()

    def snapshot(self):
        source = self.last_source
        if not self.is_selection(source):
            raise RuntimeError('Select Music or a regular playlist first')
        view = source.get_entry_view()
        model = view.props.model if view is not None else source.props.query_model
        if model is None:
            raise RuntimeError('No visible tracks')
        count = model.iter_n_children(None)
        entries = [model.get_value(model.get_iter(Gtk.TreePath.new_from_string(str(i))), 0)
                   for i in range(count)]
        if model.iter_n_children(None) != count or (view is not None and view.props.model != model):
            raise RuntimeError('Selection changed during snapshot; try again')
        grouped = group_albums(entries, include_unknown=read_include_unknown())
        if not grouped:
            raise RuntimeError('No eligible albums in the selected view')
        return GroupDeck.create(source.props.name,
                                {encode_key(k): [uri(e) for e in v] for k, v in grouped.items()})

    def replace(self, operation):
        if self.pending or self.dialog is not None:
            return
        def go():
            try:
                new = self.snapshot() if operation == 'new' else self.deck.reshuffle()
                c = new.candidate(self.lookup)
                if c is None:
                    raise RuntimeError('No available tracks')
                self.start(new, c)
            except Exception as exc:
                LOG.exception('Album Shuffle replacement')
                self.message('Cannot start Album Shuffle', str(exc))
        if not self.deck or not self.deck.pending:
            go()
            return
        dlg = Gtk.MessageDialog(transient_for=self.shell.props.window, modal=True,
                                message_type=Gtk.MessageType.QUESTION,
                                buttons=Gtk.ButtonsType.OK_CANCEL, text='Replace unfinished Album Shuffle?')
        dlg.format_secondary_text('Reshuffle keeps the original album membership.' if operation == 'reshuffle'
                                  else 'New Shuffle uses the last selected Music or playlist filters.')
        dlg.set_default_response(Gtk.ResponseType.CANCEL)
        self.dialog = dlg
        def response(d, r):
            self.dialog = None
            d.destroy()
            if self.active and r == Gtk.ResponseType.OK:
                go()
        dlg.connect('response', response)
        dlg.show_all()

    def start(self, new, c, position=0):
        if self.pending or not self.active:
            return
        entry = self.lookup(c[2]) if c else None
        if entry is None:
            raise RuntimeError('Requested track unavailable')
        self.departure()
        action = self.app.lookup_action('session-restore-abandon-pending')
        if action is not None and action.get_enabled():
            action.activate(None)
        self.intent = None
        self.pending = (new, c, position, time.monotonic() + 15)
        # Suspend the native Track Shuffle mode without editing its deck.
        try:
            self.player.set_playback_state(False, False)
            same = self.owns() and uri(self.player.get_playing_entry()) == c[2]
            self.player.play_entry(entry, self.page)
            if same and self.player.set_playing_time(position) is False:
                raise RuntimeError('Could not restart or seek selected track')
            self.transition_timer = GLib.timeout_add(150, self.verify_start)
        except Exception:
            self.pending = None
            if self.owns():
                self.player.stop()
            self.refresh()
            raise
        self.refresh()

    def verify_start(self):
        if not self.pending or not self.active:
            self.transition_timer = None
            return GLib.SOURCE_REMOVE
        new, c, pos, deadline = self.pending
        try:
            if self.owns() and self.playing() and uri(self.player.get_playing_entry()) == c[2]:
                if pos and self.player.set_playing_time(pos) is False:
                    raise RuntimeError('Waiting for seek')
                if pos:
                    observed = self.playing_time()
                    if observed is None or abs(observed - pos) > 3:
                        raise RuntimeError('Waiting for seek verification')
                if not new.commit(c, c[2]):
                    raise RuntimeError('Candidate no longer valid')
                self.deck, self.position = new, pos
                self.pending = self.transition_timer = None
                self.save(True)
                self.refresh(True)
                self.follow_music()
                return GLib.SOURCE_REMOVE
        except Exception:
            LOG.debug('Waiting for album transition', exc_info=True)
        if time.monotonic() >= deadline:
            self.pending = self.transition_timer = None
            if self.owns():
                self.player.stop()
            self.refresh()
            self.message('Album Shuffle did not start', 'Previous saved queue was retained.')
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    def resume(self):
        if not self.deck or not self.deck.current or self.pending:
            return
        if self.session_playing() and self.playing():
            return
        try:
            new = GroupDeck.restore(self.deck.serialize())
            self.start(new, ('history', new.cursor, new.current), self.position)
        except Exception as exc:
            self.message('Cannot resume Album Shuffle', str(exc))

    def activate_group(self, key):
        if not self.deck or self.pending:
            return
        if self.deck.current and self.deck.owner[self.deck.current] == key:
            self.resume()
            return
        try:
            new = GroupDeck.restore(self.deck.serialize())
            c = new.candidate(self.lookup, group=key)
            if c is not None:
                self.start(new, c)
        except Exception as exc:
            self.message('Cannot play album', str(exc))

    def activate_track(self, key, u):
        if not self.deck or self.pending or self.deck.owner.get(u) != key:
            return
        if u == self.deck.current:
            self.resume()
            return
        # Explicit replay of heard tracks uses history. For an upcoming
        # group, begin at its first remaining track to preserve album order.
        if u not in self.deck.heard:
            self.activate_group(key)
            return
        try:
            new = GroupDeck.restore(self.deck.serialize())
            self.start(new, ('history', new.history.index(u), u))
        except Exception as exc:
            self.message('Cannot play track', str(exc))

    def refresh(self, scroll=False):
        if self.view is not None and self.shell.props.selected_page == self.page:
            try:
                self.view.refresh(scroll)
            except Exception:
                LOG.exception('Cannot refresh Album Shuffle queue')

    def do_deactivate(self):
        if self.active:
            self.departure()
        self.active = False
        self.pending = None
        for field in ('timer', 'transition_timer', 'follow_timer'):
            timer = getattr(self, field, None)
            if timer is not None:
                GLib.source_remove(timer)
                setattr(self, field, None)
        if self.dialog is not None:
            self.dialog.destroy()
            self.dialog = None
        self._remove_button()
        for obj, handler in reversed(self.connections):
            try:
                obj.disconnect(handler)
            except (RuntimeError, TypeError):
                pass
        self.connections.clear()
        for name in self.actions:
            self.app.remove_plugin_menu_item('tools', name)
            self.app.remove_action(name)
        self.actions.clear()
        if self.view:
            self.view.close()
        if self.page:
            try:
                if self.owns():
                    self.player.stop()
                self.page.delete_thyself()
            except Exception:
                LOG.exception('Album Shuffle source cleanup')
        if self.order:
            self.order.controller = None
        self.page = self.order = self.view = None


def paint_playing_row(tree, cell, highlighted):
    """Playback marker independent of GTK's interactive row selection."""
    cell.set_property('weight', 700 if highlighted else 400)
    cell.set_property('cell-background-set', False)
    cell.set_property('foreground-set', False)
    if not highlighted:
        return
    style = tree.get_style_context()
    has_bg, bg = style.lookup_color('theme_selected_bg_color')
    has_fg, fg = style.lookup_color('theme_selected_fg_color')
    if has_bg and has_fg:
        cell.set_property('cell-background-rgba', bg)
        cell.set_property('foreground-rgba', fg)
    # Themes without these named colors still get a bold playback marker.


class QueueView:
    def __init__(self, controller):
        self.c = controller
        self.widget = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.widget.set_border_width(10)
        self.label = Gtk.Label(xalign=0)
        self.label.set_line_wrap(True)
        self.widget.pack_start(self.label, False, False, 0)
        bar = Gtk.Box(spacing=6)
        self.resume = Gtk.Button(label='Resume Shuffle')
        self.reshuffle = Gtk.Button(label='Reshuffle')
        new = Gtk.Button(label='New Shuffle')
        self.new = new
        self.resume.connect('clicked', lambda *_: controller.resume())
        self.reshuffle.connect('clicked', lambda *_: controller.replace('reshuffle'))
        new.connect('clicked', lambda *_: controller.replace('new'))
        for b in (self.resume, self.reshuffle, new):
            bar.pack_start(b, False, False, 0)
        self.widget.pack_start(bar, False, False, 0)
        prefs = read_json(QUEUE_PREFS)
        self.full_paths = not isinstance(prefs, dict) or prefs.get('full_paths', True) is not False
        self.path_toggle = Gtk.CheckButton(label='Show full folder paths')
        self.path_toggle.set_active(self.full_paths)
        self.path_toggle.set_tooltip_text('Change folder labels only; shuffle order and bookmarks stay unchanged.')
        bar.pack_end(self.path_toggle, False, False, 0)
        self.path_toggle.connect('toggled', self.toggle_paths)
        self.store = Gtk.TreeStore(str, str, str, str, str, str)
        self.tree = Gtk.TreeView(model=self.store)
        self.highlight = None
        self.expanded_keys = set()
        self.tree.connect('row-expanded', self.expansion_changed, True)
        self.tree.connect('row-collapsed', self.expansion_changed, False)
        self.tree.set_tooltip_column(5)
        for i, name in enumerate(('Status', 'Album / Track', 'Artist')):
            cell = Gtk.CellRendererText()
            col = Gtk.TreeViewColumn(name, cell, text=i)
            col.set_cell_data_func(cell, self.paint_cell)
            col.set_resizable(True)
            self.tree.append_column(col)
        self.tree.connect('row-activated', self.activate)
        scroller = Gtk.ScrolledWindow()
        scroller.add(self.tree)
        self.widget.pack_start(scroller, True, True, 0)
        self.signature = None
        self.fill_id = None
        self.rows = {}
        self.group_rows = {}
        self.current = None

    def close(self):
        if self.fill_id is not None:
            GLib.source_remove(self.fill_id)
            self.fill_id = None

    def expansion_changed(self, _tree, it, _path, expanded):
        key = self.store.get_value(it, 3)
        if expanded:
            self.expanded_keys.add(key)
        else:
            self.expanded_keys.discard(key)
        self.tree.queue_draw()

    def paint_cell(self, _column, cell, model, it, *_args):
        row = model[it]
        active = False
        if self.highlight is not None and row[3] == self.highlight[0]:
            if row[4]:
                active = row[4] == self.highlight[1]
            else:
                active = not self.tree.row_expanded(model.get_path(it))
        paint_playing_row(self.tree, cell, active)

    def update_highlight(self, deck):
        target = ((deck.owner[deck.current], deck.current)
                  if deck and deck.current and self.c.session_playing() else None)
        if target != self.highlight:
            self.highlight = target
            self.tree.queue_draw()

    def toggle_paths(self, button):
        self.full_paths = button.get_active()
        try:
            write_json(QUEUE_PREFS, {'full_paths': self.full_paths})
        except OSError:
            LOG.exception('Could not save queue display preference')
        # Edit labels in place: keep expansion, selection, scroll and active deck.
        if self.c.deck is not None:
            for key, row in self.group_rows.items():
                path = self.group_path(key)
                if path:
                    self.store.set_value(row, 1, self.folder_label(path))

    def folder_label(self, path):
        return path if self.full_paths else (path.rstrip('/').rsplit('/', 1)[-1] or path)

    def activate(self, _tree, path, _column):
        row = self.store[path]
        if row[4]:
            self.c.activate_track(row[3], row[4])
        else:
            self.c.activate_group(row[3])

    def status(self, u):
        d = self.c.deck
        if u == d.current:
            return 'Playing' if self.c.session_playing() and self.c.playing() else 'Bookmark'
        return 'Played' if u in d.heard else 'Upcoming'

    def metadata(self, u):
        entry = self.c.lookup(u)
        if entry is None:
            return u.rsplit('/', 1)[-1], ''
        p = RB.RhythmDBPropType
        return entry.get_string(p.TITLE) or u, entry.get_string(p.ARTIST) or ''

    def group_path(self, key):
        raw = json.loads(key)
        if isinstance(raw, list) and len(raw) == 3 and raw[0] == '__unknown_album_folder__':
            return folder_path(raw[1])
        return ''

    def group_label(self, key):
        path = self.group_path(key)
        for u in self.c.deck.groups[key]:
            entry = self.c.lookup(u)
            if entry is not None:
                album = entry.get_string(RB.RhythmDBPropType.ALBUM) or ''
                artist = entry.get_string(RB.RhythmDBPropType.ALBUM_ARTIST) or ''
                return (self.folder_label(path) if path else album or 'Unknown album'), artist
        return (self.folder_label(path) if path else 'Unavailable album'), ''

    def refresh(self, scroll=False):
        d = self.c.deck
        self.update_highlight(d)
        busy = self.c.pending is not None
        self.resume.set_sensitive(bool(d and d.current and not busy))
        self.reshuffle.set_sensitive(bool(d and not busy))
        self.new.set_sensitive(not busy)
        if not d:
            self.label.set_text('No saved shuffle. Choose Music filters and New Shuffle. ' + self.c.legacy_warning)
            return
        self.label.set_text('%s · %d albums · %d tracks · %d remaining · %s%s' %
                            (d.source, len(d.groups), len(d.owner), len(d.owner)-len(d.heard),
                             'Starting…' if busy else 'Playing' if self.c.session_playing() and self.c.playing() else 'Suspended',
                             (' · ' + self.c.legacy_warning) if self.c.legacy_warning else ''))
        # Only rebuild when group order changes; ordinary track changes update
        # the two affected rows, not 40,000 GTK cells.
        order = list(dict.fromkeys([d.owner[u] for u in d.history if d.owner[u] not in d.pending] +
                                   d.pending + d.order))
        signature = (d.generation, tuple(order))
        if signature != self.signature:
            self.close()
            expanded = self.expanded_keys.copy() if self.signature and self.signature[0] == d.generation else set()
            self.store.clear()
            self.expanded_keys = expanded.intersection(d.groups)
            self.rows.clear()
            self.group_rows.clear()
            self.signature = signature
            self.iter = iter(order)
            self.fill_id = GLib.idle_add(self.fill)
        else:
            for u in {self.current, d.current}:
                if u in self.rows:
                    self.store.set_value(self.rows[u], 0, self.status(u))
            for key in {d.owner.get(self.current), d.owner.get(d.current)}:
                if key in self.group_rows:
                    self.store.set_value(self.group_rows[key], 0, self.group_status(key))
        self.current = d.current
        if scroll:
            self.scroll()

    def group_status(self, key):
        d = self.c.deck
        if d.current and d.owner[d.current] == key:
            return self.status(d.current)
        return 'Played' if key not in d.pending else 'Upcoming'

    def fill(self):
        d = self.c.deck
        if not d or d.generation != self.signature[0]:
            self.fill_id = None
            return GLib.SOURCE_REMOVE
        for _ in range(30):
            key = next(self.iter, None)
            if key is None:
                self.fill_id = None
                self.scroll()
                return GLib.SOURCE_REMOVE
            name, artist = self.group_label(key)
            parent = self.store.append(None, (self.group_status(key), name, artist, key, '', GLib.markup_escape_text(self.group_path(key))))
            self.group_rows[key] = parent
            for u in d.groups[key]:
                title, artist = self.metadata(u)
                self.rows[u] = self.store.append(parent, (self.status(u), title, artist, key, u, ''))
            if key in self.expanded_keys:
                self.tree.expand_row(self.store.get_path(parent), False)
        return GLib.SOURCE_CONTINUE

    def scroll(self):
        if self.c.deck and self.c.deck.current in self.rows:
            key = self.c.deck.owner[self.c.deck.current]
            parent = self.store.get_path(self.group_rows[key])
            path = (self.store.get_path(self.rows[self.c.deck.current])
                    if self.tree.row_expanded(parent) else parent)
            self.tree.scroll_to_cell(path, None, True, 0.5, 0)

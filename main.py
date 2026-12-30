"""PDF Pen - a light PDF annotator written with Kivy."""
import copy
import hashlib
import json
import os
import queue
import threading
import traceback

from kivy.config import Config
from kivy.utils import platform

if platform != "android":
    # no red dots on right click; phone-shaped window for testing
    Config.set("input", "mouse", "mouse,disable_multitouch")
    Config.set("graphics", "width", "400")
    Config.set("graphics", "height", "820")

from kivy.app import App
from kivy.clock import Clock
from kivy.core.image import Image as CoreImage
from kivy.core.window import Window
from kivy.graphics import Color, Line, Rectangle
from kivy.graphics.texture import Texture
from kivy.metrics import dp, sp
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.button import Button
from kivy.uix.filechooser import FileChooserListView
from kivy.uix.label import Label
from kivy.uix.popup import Popup
from kivy.uix.slider import Slider
from kivy.uix.stencilview import StencilView
from kivy.uix.textinput import TextInput

from pdf_backend import create_backend
from pdf_export import MARK_ALPHA, export_pdf

MAX_SIDE = 2048      # largest texture side for the whole-page image
MAX_ZOOM = 8.0
ACTIVE = (0.16, 0.45, 0.85, 1)
IDLE = (0.24, 0.24, 0.27, 1)

PEN_COLORS = ["000000", "d32f2f", "1565c0", "2e7d32",
              "f57c00", "7b1fa2", "795548", "ffffff"]
MARK_COLORS = ["ffeb3b", "76ff03", "40c4ff", "ff80ab",
               "ffab40", "b388ff", "64ffda", "ff8a80"]


def rgb(hex_color):
    return [int(hex_color[i:i + 2], 16) / 255 for i in (0, 2, 4)]


def make_texture(image):
    """Turn a backend result into a GL texture (Kivy thread only)."""
    if image[0] == "raw":
        _, w, h, data = image
        texture = Texture.create(size=(w, h), colorfmt="rgba")
        texture.blit_buffer(data, colorfmt="rgba", bufferfmt="ubyte")
        texture.flip_vertical()
        # keep the pixels so Android can restore the texture after a pause
        texture.add_reload_observer(
            lambda t: t.blit_buffer(data, colorfmt="rgba", bufferfmt="ubyte"))
        return texture
    texture = CoreImage(image[1], nocache=True, keep_data=True).texture
    os.remove(image[1])
    return texture


def mouse_button(touch):
    """'left', 'right', 'scrollup'... or '' for a finger or stylus."""
    return getattr(touch, "button", None) or ""


class Worker(threading.Thread):
    """Runs slow jobs (PDF calls) one at a time, off the UI thread."""

    def __init__(self):
        super().__init__(daemon=True)
        self.jobs = queue.Queue()
        self.start()

    def submit(self, job, done):
        self.jobs.put((job, done))

    def run(self):
        while True:
            job, done = self.jobs.get()
            try:
                result, error = job(), None
            except Exception as exc:
                traceback.print_exc()
                result, error = None, str(exc) or exc.__class__.__name__
            Clock.schedule_once(lambda dt, d=done, r=result, e=error: d(r, e))
            if platform == "android":
                import jnius
                jnius.detach()


class PageView(StencilView):
    """Shows one page; handles drawing, erasing, panning and pinch zoom."""

    def __init__(self, app, **kwargs):
        super().__init__(**kwargs)
        self.app = app
        self.page_size = None          # (w, h) in points
        self.base = None               # whole-page texture
        self.detail = None             # (texture, x, y, w, h, scale) sharp tile
        self.zoom = 1.0
        self.page_left = self.page_top = 0.0     # screen position of the page's top-left
        self.touches = {}
        self.sources = {}              # where each contact began, and from what
        self.stroke = None
        self.locked = False            # true after a pinch until fingers lift
        self.generation = 0
        self._sharpen = Clock.create_trigger(self.request_detail, 0.25)
        self.bind(size=lambda *a: self.reset_view(), pos=lambda *a: self.reset_view())
        # after rotating the phone, draw the page again at the new width
        self._rerender = Clock.create_trigger(self.check_resolution, 0.3)
        self.bind(width=lambda *a: self._rerender())

    # ---- geometry --------------------------------------------------------
    @property
    def scale(self):
        """Screen pixels per PDF point."""
        return self.width / self.page_size[0] * self.zoom

    def page_rect(self):
        w, h = self.page_size[0] * self.scale, self.page_size[1] * self.scale
        return self.page_left, self.page_top - h, w, h

    def to_page(self, x, y):
        w, h = self.page_size[0] * self.scale, self.page_size[1] * self.scale
        return (x - self.page_left) / w, (self.page_top - y) / h

    def clamp(self):
        _, _, w, h = self.page_rect()
        if w <= self.width:
            self.page_left = self.x + (self.width - w) / 2
        else:
            self.page_left = min(self.x, max(self.right - w, self.page_left))
        if h <= self.height:
            self.page_top = self.y + self.height - (self.height - h) / 2
        else:
            self.page_top = max(self.y + self.height, min(self.y + h, self.page_top))

    def reset_view(self):
        self.zoom, self.detail, self.stroke = 1.0, None, None
        if self.page_size:
            self.page_left, self.page_top = self.x, self.y + self.height
            self.clamp()
        self.redraw()

    def zoom_at(self, factor, cx, cy):
        u, v = self.to_page(cx, cy)
        self.zoom = max(1.0, min(MAX_ZOOM, self.zoom * factor))
        self.page_left = cx - u * self.page_size[0] * self.scale
        self.page_top = cy + v * self.page_size[1] * self.scale

    def changed_view(self):
        self.clamp()
        self.redraw()
        self._sharpen()

    # ---- rendering -------------------------------------------------------
    def set_page(self, size, texture):
        self.page_size, self.base = size, texture
        self.generation += 1
        self.reset_view()
        self._rerender()

    def check_resolution(self, *_):
        if not self.page_size or self.touches:
            return
        w, h = self.page_size
        wanted = int(w * min(max(self.width, 320) * 1.5 / w, MAX_SIDE / max(w, h)))
        if abs(wanted - self.base.width) > 0.2 * self.base.width:
            self.app.go_to(self.app.index)

    def request_detail(self, *_):
        if not self.page_size or self.touches:
            return
        x, y, w, h = self.page_rect()
        # only needed when zoomed past the resolution of the base image
        if w <= self.base.width * 1.1:
            self.detail = None
            self.redraw()
            return
        scale = self.scale
        ox = max(0, int(self.x - self.page_left))
        oy = max(0, int(self.page_top - (self.y + self.height)))
        tw = int(min(self.width, w - ox, MAX_SIDE))
        th = int(min(self.height, h - oy, MAX_SIDE))
        if tw < 1 or th < 1:
            return
        index, generation = self.app.index, self.generation

        def done(image, error):
            if (error is None and generation == self.generation
                    and abs(scale - self.scale) < 1e-6):
                self.detail = (make_texture(image), ox, oy, tw, th, scale)
                self.redraw()
            elif image and image[0] == "file":
                os.remove(image[1])

        self.app.worker.submit(
            lambda: self.app.backend.render(index, scale, ox, oy, tw, th), done)

    def redraw(self):
        self.canvas.clear()
        if not self.page_size:
            return
        x, y, w, h = self.page_rect()
        with self.canvas:
            Color(1, 1, 1, 1)
            Rectangle(pos=(x, y), size=(w, h), texture=self.base)
            if self.detail and abs(self.detail[5] - self.scale) < 1e-6:
                tex, ox, oy, tw, th, _ = self.detail
                Rectangle(pos=(x + ox, self.page_top - oy - th), size=(tw, th), texture=tex)
            for stroke in self.app.page_strokes():
                self.draw_stroke(stroke)
            if self.stroke:
                self.draw_stroke(self.stroke)

    def draw_stroke(self, stroke):
        x, y, w, h = self.page_rect()
        pts = []
        for u, v in stroke["pts"]:
            pts += (x + u * w, self.page_top - v * h)
        if len(pts) == 2:
            pts += (pts[0] + 0.5, pts[1])
        alpha = MARK_ALPHA if stroke["tool"] == "mark" else 1
        Color(*stroke["color"], alpha)
        width = max(1.01, stroke["width"] * self.scale / 2)
        # Kivy has a vertex limit per Line, so long strokes are split
        for i in range(0, len(pts) - 2, 1000):
            Line(points=pts[i:i + 1002], width=width, cap="round",
                 joint="bevel" if alpha < 1 else "round")

    # ---- input -----------------------------------------------------------
    def on_touch_down(self, touch):
        if not self.collide_point(*touch.pos) or not self.page_size:
            return False
        self.app.page_box.focus = False
        button = mouse_button(touch)
        if button.startswith("scroll"):        # laptop mouse wheel = pinch
            if button in ("scrolldown", "scrollup"):
                self.zoom_at(1.15 if button == "scrolldown" else 1 / 1.15, *touch.pos)
                self.changed_view()
            return True
        # Safety net: if one finger is also reported as a mouse, count it once.
        is_mouse = touch.device == "mouse"
        for pos, other_is_mouse in self.sources.values():
            if (other_is_mouse != is_mouse
                    and _distance(*touch.pos, pos, pos) < dp(20)):
                return True
        touch.grab(self)
        self.touches[touch.uid] = touch.pos
        self.sources[touch.uid] = (touch.pos, is_mouse)
        if len(self.touches) > 1:              # second finger: pinch, not ink
            self.stroke, self.locked = None, True
            self.redraw()
            return True
        tool = "move" if button == "right" else self.app.tool
        touch.ud["tool"] = tool
        touch.ud["start"] = touch.pos
        if tool == "erase":
            self.app.erase_at(*self.to_page(*touch.pos))
        elif tool in ("pen", "mark"):
            u, v = self.to_page(*touch.pos)
            if 0 <= u <= 1 and 0 <= v <= 1:
                style = self.app.styles[tool]
                self.stroke = {"tool": tool, "color": rgb(style["color"]),
                               "width": style["width"], "pts": [[u, v]]}
                self.redraw()
        return True

    def on_touch_move(self, touch):
        if touch.grab_current is not self or touch.uid not in self.touches:
            return False
        old = dict(self.touches)
        self.touches[touch.uid] = touch.pos
        if len(self.touches) > 1:
            a, b = list(self.touches)[:2]
            (ax, ay), (bx, by) = old[a], old[b]
            (cx, cy), (dx, dy) = self.touches[a], self.touches[b]
            before = ((ax - bx) ** 2 + (ay - by) ** 2) ** 0.5
            after = ((cx - dx) ** 2 + (cy - dy) ** 2) ** 0.5
            if before > dp(10) and after > dp(10):
                self.zoom_at(after / before, (ax + bx) / 2, (ay + by) / 2)
            self.page_left += (cx + dx - ax - bx) / 2
            self.page_top += (cy + dy - ay - by) / 2
            self.changed_view()
        elif not self.locked:
            tool = touch.ud.get("tool")
            px, py = old[touch.uid]
            if tool == "move":
                self.page_left += touch.x - px
                self.page_top += touch.y - py
                self.changed_view()
            elif tool == "erase":
                steps = int(max(abs(touch.x - px), abs(touch.y - py)) / dp(6)) + 1
                for i in range(1, steps + 1):
                    self.app.erase_at(*self.to_page(px + (touch.x - px) * i / steps,
                                                    py + (touch.y - py) * i / steps))
            elif self.stroke:
                u, v = self.to_page(*touch.pos)
                u, v = min(1, max(0, u)), min(1, max(0, v))
                lu, lv = self.stroke["pts"][-1]
                _, _, w, h = self.page_rect()
                if abs(u - lu) * w + abs(v - lv) * h >= 2:
                    self.stroke["pts"].append([u, v])
                    self.redraw()
        return True

    def on_touch_up(self, touch):
        if touch.grab_current is not self or touch.uid not in self.touches:
            return False
        touch.ungrab(self)
        del self.touches[touch.uid]
        self.sources.pop(touch.uid, None)
        if not self.touches:
            if self.stroke:
                stroke, self.stroke = self.stroke, None
                self.app.add_stroke(stroke)
            elif (not self.locked and touch.ud.get("tool") == "move" and self.zoom == 1):
                dx = touch.x - touch.ud["start"][0]
                if abs(dx) > self.width * 0.3 and abs(dx) > 2 * abs(
                        touch.y - touch.ud["start"][1]):
                    self.app.go_to(self.app.index + (1 if dx < 0 else -1))
            self.locked = False
            self._sharpen()
        return True


class ToolButton(Button):
    """Tap to select. Hold (or right-click) to open the options menu."""

    def __init__(self, on_tap, on_hold=None, **kwargs):
        kwargs.setdefault("font_size", sp(13))
        super().__init__(background_normal="", background_color=IDLE, **kwargs)
        self.on_tap, self.on_hold = on_tap, on_hold
        self._timer = None
        self._held = False

    def on_touch_down(self, touch):
        if not self.collide_point(*touch.pos):
            return False
        if mouse_button(touch).startswith("scroll"):
            return True
        touch.grab(self)
        self._held = False
        if self.on_hold:
            if mouse_button(touch) == "right":
                self._hold()
            else:
                self._timer = Clock.schedule_once(self._hold, 0.45)
        return True

    def _hold(self, *_):
        self._held = True
        self.on_hold()

    def on_touch_up(self, touch):
        if touch.grab_current is not self:
            return False
        touch.ungrab(self)
        if self._timer:
            self._timer.cancel()
        if not self._held and self.collide_point(*touch.pos):
            self.on_tap()
        return True


class PdfPenApp(App):
    title = "PDF Pen"

    def build(self):
        Window.clearcolor = (0.13, 0.13, 0.14, 1)
        Window.softinput_mode = "below_target"
        self.cache = os.path.join(self.user_data_dir, "cache")
        self.notes = os.path.join(self.user_data_dir, "notes")
        os.makedirs(self.cache, exist_ok=True)
        os.makedirs(self.notes, exist_ok=True)
        for name in os.listdir(self.cache):
            os.remove(os.path.join(self.cache, name))

        self.worker = Worker()
        self.backend = create_backend(self.cache)
        self.path = self.name_shown = self.note_file = None
        self.count, self.index, self.opened = 0, 0, 0
        self.strokes, self.undo_stack = {}, []
        self.tool = "move"
        self.styles = {"pen": {"color": "d32f2f", "width": 2.0},
                       "mark": {"color": "ffeb3b", "width": 14.0},
                       "erase": {"width": 14.0}}
        self._autosave = Clock.create_trigger(lambda dt: self.save_notes(), 1.0)

        root = BoxLayout(orientation="vertical")
        bar = BoxLayout(size_hint_y=None, height=dp(48), spacing=dp(2))
        self.tool_buttons = {}
        bar.add_widget(ToolButton(self.open_dialog, text="Open"))
        for key, text, hold in (("move", "Move", None), ("pen", "Pen", "pen"),
                                ("mark", "Mark", "mark"), ("erase", "Erase", "erase")):
            button = ToolButton(
                lambda k=key: self.select(k),
                (lambda k=hold: self.tool_menu(k)) if hold else None, text=text)
            self.tool_buttons[key] = button
            bar.add_widget(button)
        bar.add_widget(ToolButton(self.undo, text="Undo"))
        bar.add_widget(ToolButton(self.export_dialog, text="Export"))

        nav = BoxLayout(size_hint_y=None, height=dp(42), spacing=dp(2),
                        padding=(0, dp(2), 0, dp(2)))
        nav.add_widget(ToolButton(lambda: self.go_to(self.index - 1), text="<",
                                  font_size=sp(20)))
        self.page_box = TextInput(multiline=False, input_filter="int",
                                  input_type="number", halign="center",
                                  font_size=sp(16), size_hint_x=0.7,
                                  padding=[dp(4), (dp(38) - sp(19)) / 2])
        self.page_box.bind(on_text_validate=self.jump)
        nav.add_widget(self.page_box)
        self.total = Label(text="/ 0", size_hint_x=0.7)
        nav.add_widget(self.total)
        nav.add_widget(ToolButton(self.jump, text="Go"))
        nav.add_widget(ToolButton(lambda: self.go_to(self.index + 1), text=">",
                                  font_size=sp(20)))

        # portrait: two rows. Landscape: one row, to leave room for the page.
        header = BoxLayout(size_hint_y=None, spacing=dp(2))
        header.add_widget(bar)
        header.add_widget(nav)
        root.add_widget(header)

        def arrange(*_):
            wide = Window.width > Window.height
            header.orientation = "horizontal" if wide else "vertical"
            header.height = dp(48) if wide else dp(90)
            bar.size_hint_x, nav.size_hint_x = (0.62, 0.38) if wide else (1, 1)
            nav.height = dp(48) if wide else dp(42)

        Window.bind(size=arrange)
        arrange()

        self.view = PageView(self)
        root.add_widget(self.view)
        self.status = Label(text="Tap Open to choose a PDF", size_hint_y=None,
                            height=dp(24), font_size=sp(12), shorten=True)
        self.status.bind(size=lambda w, s: setattr(w, "text_size", s))
        self.status.halign = "center"
        root.add_widget(self.status)

        self.select("move")
        Window.bind(on_key_down=self.on_key)
        return root

    def on_start(self):
        import sys
        if platform != "android" and len(sys.argv) > 1:
            path = os.path.abspath(sys.argv[1])
            self.load(path, os.path.basename(path))

    def on_pause(self):
        self.save_notes()
        return True

    def on_stop(self):
        self.save_notes()

    def on_key(self, window, key, scancode, codepoint, modifiers):
        if self.page_box.focus:
            return False
        if key in (275, 281):      # right arrow / page down
            self.go_to(self.index + 1)
        elif key in (276, 280):    # left arrow / page up
            self.go_to(self.index - 1)
        elif codepoint == "z" and "ctrl" in modifiers:
            self.undo()
        else:
            return False
        return True

    # ---- messages --------------------------------------------------------
    def message(self, title, text):
        label = Label(text=text, halign="center", valign="middle")
        label.bind(size=lambda w, s: setattr(w, "text_size", s))
        Popup(title=title, content=label, size_hint=(0.9, 0.35)).open()

    # ---- opening and pages -----------------------------------------------
    def open_dialog(self):
        if platform == "android":
            import android_files
            self.opened += 1
            destination = os.path.join(
                self.cache, "doc_%d_%d.pdf" % (os.getpid(), self.opened))

            def done(path, name, error):
                if error:
                    self.message("Could not open", error)
                else:
                    self.load(path, name)

            android_files.pick_pdf(destination, done)
            return
        box = BoxLayout(orientation="vertical", spacing=dp(4))
        chooser = FileChooserListView(path=os.getcwd(), filters=["*.pdf", "*.PDF"])
        box.add_widget(chooser)
        popup = Popup(title="Open PDF", content=box, size_hint=(0.95, 0.9))

        def pick(*_):
            if chooser.selection:
                popup.dismiss()
                path = chooser.selection[0]
                self.load(path, os.path.basename(path))

        button = Button(text="Open selected", size_hint_y=None, height=dp(48))
        button.bind(on_release=pick)
        chooser.bind(on_submit=pick)
        box.add_widget(button)
        popup.open()

    def load(self, path, name):
        self.save_notes()
        self.status.text = "Opening %s..." % name

        def job():
            count = self.backend.open(path)
            digest = hashlib.sha1(str(os.path.getsize(path)).encode())
            with open(path, "rb") as f:
                digest.update(f.read(65536))
                f.seek(max(0, os.path.getsize(path) - 65536))
                digest.update(f.read())
            return count, digest.hexdigest()

        def done(result, error):
            if error:
                self.status.text = "Could not open the file"
                self.message("Could not open",
                             "The file is damaged or password-protected.\n" + error)
                return
            old = self.path
            self.count, key = result
            self.path, self.name_shown, self.index = path, name, 0
            if (platform == "android" and old and old != path
                    and os.path.exists(old)):
                os.remove(old)
            self.note_file = os.path.join(self.notes, key + ".json")
            self.strokes, self.undo_stack = {}, []
            if os.path.exists(self.note_file):
                try:
                    with open(self.note_file) as f:
                        self.strokes = {int(k): v for k, v in json.load(f).items()}
                except (OSError, ValueError):
                    pass
            self.total.text = "/ %d" % self.count
            self.go_to(0)

        self.view.page_size = None
        self.view.redraw()
        self.worker.submit(job, done)

    def go_to(self, index):
        if not self.count:
            return
        self.index = max(0, min(self.count - 1, index))
        self.page_box.text = str(self.index + 1)
        self.status.text = "Loading page %d..." % (self.index + 1)
        wanted, path = self.index, self.path
        view_width = max(self.view.width, 320)
        self.view.page_size = None       # no drawing while the page loads
        self.view.redraw()

        def job():
            if wanted != self.index:     # user already moved on
                return None
            w, h = self.backend.page_size(wanted)
            scale = min(view_width * 1.5 / w, MAX_SIDE / max(w, h))
            image = self.backend.render(wanted, scale, 0, 0,
                                        max(1, int(w * scale)), max(1, int(h * scale)))
            return (w, h), image

        def done(result, error):
            if error:
                self.status.text = "Page error: " + error
            elif result and wanted == self.index and path == self.path:
                self.view.set_page(result[0], make_texture(result[1]))
                self.status.text = self.name_shown
            elif result and result[1][0] == "file":
                os.remove(result[1][1])

        self.worker.submit(job, done)

    def jump(self, *_):
        if self.page_box.text.isdigit():
            self.go_to(int(self.page_box.text) - 1)
        self.page_box.focus = False

    # ---- tools -----------------------------------------------------------
    def select(self, tool):
        self.tool = tool
        for key, button in self.tool_buttons.items():
            button.background_color = ACTIVE if key == tool else IDLE

    def tool_menu(self, tool):
        self.select(tool)
        style = self.styles[tool]
        box = BoxLayout(orientation="vertical", spacing=dp(8), padding=dp(8))
        popup = Popup(
            title={"pen": "Pen", "mark": "Highlighter", "erase": "Eraser"}[tool],
            content=box, size_hint=(0.92, None),
            height=dp(170 if tool == "erase" else 250))
        if tool != "erase":
            colors = PEN_COLORS if tool == "pen" else MARK_COLORS
            swatches = []
            for start in (0, 4):
                row = BoxLayout(spacing=dp(8), size_hint_y=None, height=dp(40))
                for color in colors[start:start + 4]:
                    swatch = Button(background_normal="",
                                    background_color=rgb(color) + [1])
                    swatch.color_code = color
                    swatches.append(swatch)
                    row.add_widget(swatch)
                box.add_widget(row)

            def choose(button):
                style["color"] = button.color_code
                for s in swatches:
                    s.text = "[b]OK[/b]" if s is button else ""
                    s.color = (0, 0, 0, 1) if sum(rgb(s.color_code)) > 1.5 else (1, 1, 1, 1)

            for s in swatches:
                s.markup = True
                s.bind(on_release=choose)
                if s.color_code == style["color"]:
                    choose(s)

        low, high = {"pen": (0.5, 12), "mark": (6, 40), "erase": (4, 40)}[tool]
        size_label = Label(size_hint_y=None, height=dp(24))
        slider = Slider(min=low, max=high, value=style["width"], step=0.5,
                        size_hint_y=None, height=dp(44))

        def resize(_, value):
            style["width"] = value
            size_label.text = "Size: %g" % value

        slider.bind(value=resize)
        resize(slider, style["width"])
        box.add_widget(size_label)
        box.add_widget(slider)
        popup.open()

    # ---- strokes ---------------------------------------------------------
    def page_strokes(self):
        return self.strokes.get(self.index, [])

    def add_stroke(self, stroke):
        self.strokes.setdefault(self.index, []).append(stroke)
        self.undo_stack.append(("add", self.index, stroke))
        self.view.redraw()
        self._autosave()

    def erase_at(self, u, v):
        """Remove every whole stroke the eraser touches."""
        if not self.view.page_size:
            return
        pw, ph = self.view.page_size
        px, py = u * pw, v * ph
        radius = self.styles["erase"]["width"] / 2
        keep, removed = [], []
        for i, stroke in enumerate(self.page_strokes()):
            pts = [(a * pw, b * ph) for a, b in stroke["pts"]]
            reach = radius + stroke["width"] / 2
            if any(_distance(px, py, p, q) <= reach
                   for p, q in zip(pts, pts[1:] or pts)):
                removed.append((i, stroke))
            else:
                keep.append(stroke)
        if removed:
            self.strokes[self.index] = keep
            self.undo_stack.append(("erase", self.index, removed))
            self.view.redraw()
            self._autosave()

    def undo(self):
        if not self.undo_stack:
            return
        kind, page, data = self.undo_stack.pop()
        strokes = self.strokes.setdefault(page, [])
        if kind == "add":
            strokes[:] = [s for s in strokes if s is not data]
        else:
            for i, stroke in data:
                strokes.insert(i, stroke)
        if page != self.index:
            self.go_to(page)
        else:
            self.view.redraw()
        self._autosave()

    def save_notes(self):
        """Autosave, so work survives the app being closed."""
        if not self.note_file:
            return
        with open(self.note_file + ".tmp", "w") as f:
            json.dump(self.strokes, f)
        os.replace(self.note_file + ".tmp", self.note_file)

    # ---- export ----------------------------------------------------------
    def export_dialog(self):
        if not self.path:
            self.message("Export", "Open a PDF first.")
            return
        stem = os.path.splitext(self.name_shown)[0]
        if platform == "android":
            self.run_export(os.path.join(self.cache, "export.pdf"),
                            stem + "_annotated.pdf")
            return
        box = BoxLayout(orientation="vertical", spacing=dp(6), padding=dp(6))
        field = TextInput(text=os.path.join(os.path.dirname(self.path),
                                            stem + "_annotated.pdf"),
                          multiline=False)
        box.add_widget(field)
        popup = Popup(title="Export as", content=box, size_hint=(0.95, None),
                      height=dp(190))
        button = Button(text="Save", size_hint_y=None, height=dp(48))

        def go(_):
            popup.dismiss()
            self.run_export(os.path.abspath(field.text), None)

        button.bind(on_release=go)
        box.add_widget(button)
        popup.open()

    def run_export(self, destination, suggested_name):
        strokes, source = copy.deepcopy(self.strokes), self.path
        wait = Popup(title="Export", content=Label(text="Writing PDF..."),
                     size_hint=(0.8, 0.25), auto_dismiss=False)
        wait.open()

        def done(_, error):
            wait.dismiss()
            if error:
                self.message("Export failed", error)
            elif platform == "android":
                import android_files
                android_files.save_pdf(
                    destination, suggested_name,
                    lambda err: self.message("Export failed", err) if err
                    else self.message("Export", "Saved."))
            else:
                self.message("Export", "Saved:\n" + destination)

        self.worker.submit(lambda: export_pdf(source, destination, strokes), done)


def _distance(x, y, p, q):
    """Distance from (x, y) to the segment p-q."""
    dx, dy = q[0] - p[0], q[1] - p[1]
    length = dx * dx + dy * dy
    t = 0 if not length else max(0, min(1, ((x - p[0]) * dx + (y - p[1]) * dy) / length))
    return ((x - p[0] - t * dx) ** 2 + (y - p[1] - t * dy) ** 2) ** 0.5


if __name__ == "__main__":
    PdfPenApp().run()

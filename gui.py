"""
Tametsi Level Generator - desktop window

Start:  python gui.py

Runs generator.py in the background, collects the best patterns it finds
(only levels with a score above 0), creates the .puz file with writer.py and,
if you like, copies it straight into Tametsi's 'puzzles' folder.
Afterwards you only have to restart Tametsi.
"""

import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

import custom_levels

try:
  import tkinter as tk
  from tkinter import ttk, filedialog
  import modal
except ImportError:  # the core (without the window) stays importable
  tk = None

# Rendering is optional: without Pillow the clone picker falls back to a plain
# name dropdown and no previews, but the rest of the window still works.
try:
  import render
  from PIL import Image, ImageTk
  HAVE_RENDER = True
except Exception:  # noqa: BLE001 - any import trouble just disables the previews
  render = None
  Image = ImageTk = None
  HAVE_RENDER = False

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, 'gui_config.json')

THUMB_PX = 104     # thumbnail size in the clone picker gallery
PREVIEW_PX = 150   # size of the preview next to the file field

# Grid-based templates shown at the top of the picker. Each maps the internal
# generator name to (display label, size hint, template-image file name). The
# image files live in render.TEMPLATE_IMG_DIR ('Template Images'). 'clone' is
# not listed here: it is chosen by picking one of the bonus levels below the
# separator in the picker (each reuses that level's shape).
GRID_TEMPLATES = {
  'combination_lock': ('Combination Lock', 'n x n grid', 'Combination Lock.png'),
  'cl_corner_bite': ('CL Corner Bite', 'n x n grid, one corner revealed', 'CL Corner Bite.png'),
  'holey': ('Holey', 'size n gives a (2n+1) x (2n+1) grid', 'Holey.png'),
  'l_shape_grid': ('L-Shape Grid', 'recursive L shape, uses size + depth', 'L-Shape Grid.png'),
  'octagons': ('Octagons', 'n x n octagons with diamond connectors', 'Octagons.png'),
  'cross': ('Cross', 'plus shape, size n gives a 3n x 3n cross', 'Cross.png'),
  'diamond': ('Diamond', 'diamond of radius n ((2n+1) wide)', 'Diamond.png'),
  'hexagon': ('Hexagon', 'honeycomb of radius n', 'Hexagon.png'),
}

# Templates that take a second 'depth' argument in addition to the size. For all
# others the depth box stays hidden and only the size is passed through.
DEPTH_TEMPLATES = {'l_shape_grid'}

# Templates whose "size" argument is actually a file path (the shape comes from a
# file, not a grid size): 'clone' reuses a .puz, 'custom' a level-editor shape.
# For these the size box is disabled and the file path is passed through instead.
FILE_TEMPLATES = {'clone', 'custom'}

# Example line printed by the generator:  Best of round 3: ....*..*?... with score 18 and steps TETE
BEST_RE = re.compile(r'Best of round (\d+): (\S+) with score (-?[\d.]+)')

NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)  # no console window on Windows

# Upper bound on how many found levels are kept in the list. With the generator
# reporting a candidate every round (incl. trivial / unsolvable ones), the list
# could otherwise grow without limit on fast templates. When the cap is reached,
# the lowest-scoring entry is dropped, so the best levels always stay.
MAX_RESULTS = 1000


def kill_process_tree(proc):
  """Kill a subprocess AND every process it spawned.

  The generator (generator.py -> gradient_ascent) starts a multiprocessing
  worker pool, so there are several child processes. Calling proc.terminate()
  would only end the top generator.py process and leave the pool workers running
  in the background, eating CPU. We therefore kill the whole process tree.
  """
  if proc is None or proc.poll() is not None:  # nothing (still) running
    return

  if os.name == 'nt':
    # taskkill walks the child tree; /T includes the worker pool, /F forces it.
    try:
      subprocess.run(
        ['taskkill', '/F', '/T', '/PID', str(proc.pid)],
        creationflags=NO_WINDOW,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
      )
      return
    except OSError:
      pass  # fall through to the direct-kill fallback below
  else:
    # POSIX: the child runs in its own session (see start()), so one signal to
    # the process group reaches the generator and all of its workers.
    try:
      os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
      return
    except (ProcessLookupError, PermissionError, OSError):
      pass

  # Fallback: at least end the direct child if the tree kill was unavailable.
  try:
    proc.kill()
  except OSError:
    pass


# ----------------------------------------------------------------------------
# Core (no window)
# ----------------------------------------------------------------------------

class GeneratorRunner:
  """Starts generator.py as a subprocess and reports its output through a queue."""

  def __init__(self, template, size, events, depth=None, max_refine=None, refine_eps=None,
               solve_timeout=None):
    self.template = template
    self.size = size  # grid size, or the template file path for 'clone'
    self.depth = depth  # extra arg for templates that need one (e.g. l_shape_grid)
    self.events = events
    self.max_refine = max_refine  # TAMETSI_MAX_REFINE for the subprocess (refine step cap)
    self.refine_eps = refine_eps  # TAMETSI_REFINE_EPS for the subprocess (plateau abort)
    self.solve_timeout = solve_timeout  # TAMETSI_SOLVE_TIMEOUT (per-solve failsafe)
    self.proc = None
    self.stopped = False

  def start(self):
    env = dict(os.environ, PYTHONIOENCODING='utf-8', PYTHONUNBUFFERED='1',
               TAMETSI_PROGRESS='1',    # ask the generator for progress lines
               TAMETSI_REPORT_ALL='1')  # ...and for score 0 / -1 candidates too
    if self.max_refine:
      env['TAMETSI_MAX_REFINE'] = str(self.max_refine)
    if self.refine_eps:
      env['TAMETSI_REFINE_EPS'] = str(self.refine_eps)
    if self.solve_timeout:
      env['TAMETSI_SOLVE_TIMEOUT'] = str(self.solve_timeout)
    cmd = [sys.executable, '-u', 'generator.py', self.template, 'seqnum', str(self.size)]
    if self.depth is not None:
      cmd.append(str(self.depth))
    self.proc = subprocess.Popen(
      cmd,
      cwd=BASE_DIR,
      stdout=subprocess.PIPE,
      stderr=subprocess.STDOUT,
      env=env,
      creationflags=NO_WINDOW,
      # POSIX: own session/process group so stop() can signal the whole tree.
      # (Ignored on Windows, where taskkill /T handles the tree instead.)
      start_new_session=(os.name != 'nt'),
    )
    threading.Thread(target=self._read, daemon=True).start()

  def _read(self):
    for raw in self.proc.stdout:
      line = raw.decode('utf-8', errors='replace').rstrip()
      if not line:
        continue
      # Progress markers (@PROGRESS <stage> <done> <total>) drive the percentage
      # label; they are not shown in the output log.
      if line.startswith('@PROGRESS '):
        parts = line.split()
        try:
          self.events.put(('progress', parts[1], int(parts[2]), int(parts[3])))
        except (IndexError, ValueError):
          pass
        continue
      self.events.put(('line', line))
      match = BEST_RE.search(line)
      if match:
        # Stamp the arrival time here, in the reader thread, so the ETA uses
        # when the line actually came over the pipe rather than when poll()
        # happens to drain the queue (a burst would otherwise collapse to one
        # instant and skew the estimate).
        self.events.put(
          ('result', int(match.group(1)), match.group(2), float(match.group(3)), time.time()))
    self.proc.wait()
    self.events.put(('done', self.proc.returncode, self.stopped))

  def running(self):
    return self.proc is not None and self.proc.poll() is None

  def stop(self):
    self.stopped = True
    kill_process_tree(self.proc)  # ends generator.py AND its worker pool


_last_write = 0.0


def write_puzzle(template, pattern, size, depth=None):
  """Calls writer.py and returns the path of the generated .puz file."""
  global _last_write

  # The puzzle ID is the Unix time in seconds and has to be unique.
  wait = 1.1 - (time.time() - _last_write)
  if wait > 0:
    time.sleep(wait)

  cmd = [sys.executable, 'writer.py', template, pattern, str(size)]
  if depth is not None:
    cmd.append(str(depth))
  proc = subprocess.run(
    cmd,
    cwd=BASE_DIR,
    capture_output=True,
    text=True,
    encoding='utf-8',
    errors='replace',
    creationflags=NO_WINDOW,
  )
  _last_write = time.time()

  if proc.returncode != 0:
    tail = '\n'.join(proc.stderr.strip().splitlines()[-4:])
    raise RuntimeError(f'writer.py failed:\n{tail}')

  names = [line.strip() for line in proc.stdout.splitlines() if line.strip().endswith('.puz')]
  if not names:
    raise RuntimeError('writer.py did not print a file name.')

  path = os.path.join(BASE_DIR, names[-1])
  if not os.path.isfile(path):
    raise RuntimeError(f'File not found: {path}')
  return path


def puzzles_dir_of(game_dir):
  """Tametsi's 'puzzles' folder (the user may enter either the game folder or the puzzles folder)."""
  game_dir = game_dir.strip().strip('"')
  if not game_dir:
    return ''
  if os.path.basename(os.path.normpath(game_dir)).lower() == 'puzzles':
    return game_dir
  return os.path.join(game_dir, 'puzzles')


def copy_to_game(path, game_dir):
  target_dir = puzzles_dir_of(game_dir)
  os.makedirs(target_dir, exist_ok=True)

  name = os.path.basename(path)
  dest = os.path.join(target_dir, name)
  if os.path.exists(dest):  # never overwrite anything
    stem, ext = os.path.splitext(name)
    dest = os.path.join(target_dir, f'{stem}_{time.strftime("%H%M%S")}{ext}')

  shutil.copy2(path, dest)
  return dest


def guess_game_dir():
  candidates = [
    r'C:\Program Files (x86)\Steam\steamapps\common\Tametsi',
    r'C:\Program Files\Steam\steamapps\common\Tametsi',
    r'D:\SteamLibrary\steamapps\common\Tametsi',
    os.path.expanduser('~/.steam/steam/steamapps/common/Tametsi'),
    os.path.expanduser('~/.local/share/Steam/steamapps/common/Tametsi'),
    os.path.expanduser('~/Library/Application Support/Steam/steamapps/common/Tametsi'),
  ]
  for candidate in candidates:
    if os.path.isdir(candidate):
      return candidate
  return ''


def load_config():
  try:
    with open(CONFIG_PATH, encoding='utf-8') as file:
      return json.load(file)
  except (OSError, ValueError):
    return {}


def save_config(config):
  try:
    with open(CONFIG_PATH, 'w', encoding='utf-8') as file:
      json.dump(config, file, indent=2)
  except OSError:
    pass


# ----------------------------------------------------------------------------
# Window
# ----------------------------------------------------------------------------

class App:
  def __init__(self, root):
    self.root = root
    root.title('Tametsi Level Generator')
    root.minsize(760, 560)

    self.events = queue.Queue()
    self.runner = None
    self.run_info = None  # (template, size or file, depth or None) of the current/last run
    self.results = []  # dicts with round, pattern, score
    self.started_at = 0.0
    self.last_string_at = 0.0  # when the previous candidate string arrived
    self.string_intervals = []  # recent gaps between strings, for the ETA average
    self._tree_dirty = False  # a result changed; the list is redrawn once per poll
    self.limit_seconds = 0
    self.target_score = 0
    self.stop_reason = ''

    config = load_config()

    self.template_var = tk.StringVar(value=config.get('template', 'combination_lock'))
    self.size_var = tk.IntVar(value=config.get('size', 2))
    self.depth_var = tk.IntVar(value=config.get('depth', 1))
    self.file_var = tk.StringVar(value=config.get('clone_file', ''))
    self.minutes_var = tk.IntVar(value=config.get('minutes', 0))
    self.target_var = tk.IntVar(value=config.get('target', 0))
    self.plateau_var = tk.DoubleVar(value=config.get('plateau', 0.0))  # -> TAMETSI_REFINE_EPS
    self.cap_var = tk.IntVar(value=config.get('cap', 3))               # -> TAMETSI_MAX_REFINE
    self.solve_timeout_var = tk.DoubleVar(value=config.get('solve_timeout', 5.0))  # -> TAMETSI_SOLVE_TIMEOUT
    self.game_dir_var = tk.StringVar(value=config.get('game_dir') or guess_game_dir())
    self.copy_var = tk.BooleanVar(value=config.get('copy', True))
    self.status_var = tk.StringVar(value='Ready.')
    self.progress_var = tk.StringVar(value='')  # "% until the next candidate"
    self.eta_var = tk.StringVar(value='')  # time-based estimate of the same thing
    # When checked, hide score <= 0 candidates (unsolvable / trivial ones).
    self.only_positive_var = tk.BooleanVar(value=True)
    self.choice_var = tk.StringVar(value='')  # label of the current selection

    # Picker state
    self._thumb_cache = {}    # png path -> PhotoImage for the gallery (kept to avoid GC)
    self._preview_image = None
    self._picker = None       # the open gallery window, if any
    self._editor = None       # the open level editor window, if any

    self._build()
    root.protocol('WM_DELETE_WINDOW', self.on_close)
    root.after(200, self.poll)

  def _build(self):
    pad = dict(padx=8, pady=4)
    main = ttk.Frame(self.root, padding=10)
    main.pack(fill='both', expand=True)

    settings = ttk.LabelFrame(main, text='Settings', padding=8)
    settings.pack(fill='x')
    settings.columnconfigure(3, weight=1)

    # The level/template is chosen in a visual picker (templates at the top, then
    # a separator, then the Tametsi bonus levels) instead of a dropdown.
    ttk.Label(settings, text='Level template:').grid(row=0, column=0, sticky='w', **pad)
    self.choose_button = ttk.Button(settings, text='Choose…', command=self.open_picker)
    self.choose_button.grid(row=0, column=1, sticky='w', **pad)
    self.choice_label = ttk.Label(settings, textvariable=self.choice_var)
    self.choice_label.grid(row=0, column=2, columnspan=2, sticky='w', **pad)

    ttk.Label(settings, text='Size:').grid(row=1, column=0, sticky='w', **pad)
    self.size_spin = ttk.Spinbox(settings, from_=2, to=30, textvariable=self.size_var, width=6)
    self.size_spin.grid(row=1, column=1, sticky='w', **pad)
    # The size hint and the depth control share row 1, columns 2-3: update_hint()
    # shows the depth box only for templates in DEPTH_TEMPLATES and the hint
    # otherwise, so the two never overlap.
    self.size_hint_label = ttk.Label(settings, text='Large grids get very slow.')
    self.size_hint_label.grid(row=1, column=2, columnspan=2, sticky='w', **pad)
    self.depth_label = ttk.Label(settings, text='Depth:')
    self.depth_spin = ttk.Spinbox(settings, from_=1, to=6, textvariable=self.depth_var, width=6)

    ttk.Label(settings, text='Time limit (min):').grid(row=2, column=0, sticky='w', **pad)
    self.minutes_spin = ttk.Spinbox(settings, from_=0, to=600, textvariable=self.minutes_var, width=6)
    self.minutes_spin.grid(row=2, column=1, sticky='w', **pad)
    ttk.Label(settings, text='0 = no limit, stop manually.').grid(
      row=2, column=2, columnspan=2, sticky='w', **pad)

    ttk.Label(settings, text='Target score:').grid(row=3, column=0, sticky='w', **pad)
    self.target_spin = ttk.Spinbox(settings, from_=0, to=100000, textvariable=self.target_var, width=6)
    self.target_spin.grid(row=3, column=1, sticky='w', **pad)
    ttk.Label(settings, text='Stops automatically once this score is reached (0 = off).').grid(
      row=3, column=2, columnspan=2, sticky='w', **pad)

    # Plateau: stop refining a candidate once a step's relative score gain drops
    # below this (0 = off). Maps to the generator's TAMETSI_REFINE_EPS.
    ttk.Label(settings, text='Plateau:').grid(row=4, column=0, sticky='w', **pad)
    self.plateau_spin = ttk.Spinbox(
      settings, from_=0.0, to=1.0, increment=0.01, textvariable=self.plateau_var, width=6)
    self.plateau_spin.grid(row=4, column=1, sticky='w', **pad)
    ttk.Label(settings, text='Stop refining when a step gains less than this fraction (0 = off).').grid(
      row=4, column=2, columnspan=2, sticky='w', **pad)

    # Solve timeout: give up on a single solve after this many seconds (0 = off).
    # Maps to the generator's TAMETSI_SOLVE_TIMEOUT. Pathologically slow solves
    # are unsolvable layouts, so timing them out only drops score -1 candidates
    # that would otherwise stall a whole batch at ~99%.
    ttk.Label(settings, text='Solve timeout (s):').grid(row=5, column=0, sticky='w', **pad)
    self.timeout_spin = ttk.Spinbox(
      settings, from_=0.0, to=120.0, increment=0.5, textvariable=self.solve_timeout_var, width=6)
    self.timeout_spin.grid(row=5, column=1, sticky='w', **pad)
    ttk.Label(settings, text='Give up on a single solve after this many seconds (0 = off).').grid(
      row=5, column=2, columnspan=2, sticky='w', **pad)

    # Cap: max refine steps per candidate (TAMETSI_MAX_REFINE). Three stops,
    # 2 = fastest / lower score … 4 = slowest / higher score; 3 is the default.
    ttk.Label(settings, text='Cap:').grid(row=6, column=0, sticky='w', **pad)
    self.cap_scale = tk.Scale(
      settings, from_=2, to=4, resolution=1, orient='horizontal',
      variable=self.cap_var, tickinterval=1, showvalue=False, length=120)
    self.cap_scale.grid(row=6, column=1, sticky='w', **pad)
    ttk.Label(settings, text='Max refine steps per candidate: lower = faster, higher = better score.').grid(
      row=6, column=2, columnspan=2, sticky='w', **pad)

    # Preview of the current selection (template shape or clone level).
    self.preview = ttk.Label(settings)
    self.preview.grid(row=0, column=4, rowspan=7, padx=8, pady=4, sticky='n')

    game = ttk.LabelFrame(main, text='Tametsi', padding=8)
    game.pack(fill='x', pady=(8, 0))
    game.columnconfigure(1, weight=1)

    ttk.Label(game, text='Game folder:').grid(row=0, column=0, sticky='w', **pad)
    ttk.Entry(game, textvariable=self.game_dir_var).grid(row=0, column=1, sticky='ew', **pad)
    ttk.Button(game, text='Browse…', command=self.browse).grid(row=0, column=2, **pad)
    ttk.Checkbutton(
      game, text='Automatically copy finished levels to the "puzzles" folder',
      variable=self.copy_var).grid(row=1, column=0, columnspan=3, sticky='w', **pad)

    controls = ttk.Frame(main)
    controls.pack(fill='x', pady=(8, 0))
    self.start_button = ttk.Button(controls, text='Start generating', command=self.on_start)
    self.start_button.pack(side='left')
    self.stop_button = ttk.Button(controls, text='Stop', command=self.on_stop, state='disabled')
    self.stop_button.pack(side='left', padx=(8, 0))
    ttk.Label(controls, textvariable=self.status_var).pack(side='left', padx=16)
    ttk.Label(controls, textvariable=self.progress_var).pack(side='left')
    ttk.Label(controls, textvariable=self.eta_var).pack(side='left', padx=(12, 0))

    results = ttk.LabelFrame(main, text='Levels found (best first)', padding=8)
    results.pack(fill='both', expand=True, pady=(8, 0))
    results.columnconfigure(0, weight=1)
    results.rowconfigure(0, weight=1)  # the tree row grows

    self.tree = ttk.Treeview(results, columns=('score', 'round', 'pattern'), show='headings', height=7)
    self.tree.heading('score', text='Score')
    self.tree.heading('round', text='Round')
    self.tree.heading('pattern', text='Pattern')
    self.tree.column('score', width=80, anchor='e', stretch=False)
    self.tree.column('round', width=70, anchor='e', stretch=False)
    self.tree.column('pattern', width=480)
    self.tree.grid(row=0, column=0, sticky='nsew')
    scroll = ttk.Scrollbar(results, orient='vertical', command=self.tree.yview)
    scroll.grid(row=0, column=1, sticky='ns')
    self.tree.configure(yscrollcommand=scroll.set)

    # Footer: the create button and, to its right, the score filter checkbox.
    footer = ttk.Frame(results)
    footer.grid(row=1, column=0, columnspan=2, sticky='w', pady=(8, 0))
    self.write_button = ttk.Button(
      footer, text='Create selected level', command=self.on_write, state='disabled')
    self.write_button.pack(side='left')
    ttk.Checkbutton(
      footer, text='Show only solvable & non-trivial (score > 0)',
      variable=self.only_positive_var, command=self.refresh_tree
    ).pack(side='left', padx=(12, 0))

    log_frame = ttk.LabelFrame(main, text='Output', padding=8)
    log_frame.pack(fill='both', expand=True, pady=(8, 0))
    log_frame.columnconfigure(0, weight=1)
    log_frame.rowconfigure(0, weight=1)
    self.log = tk.Text(log_frame, height=6, wrap='none', state='disabled')
    self.log.grid(row=0, column=0, sticky='nsew')
    log_scroll = ttk.Scrollbar(log_frame, orient='vertical', command=self.log.yview)
    log_scroll.grid(row=0, column=1, sticky='ns')
    self.log.configure(yscrollcommand=log_scroll.set)

    self.update_hint()

  # -- Helpers ----------------------------------------------------------------

  def update_hint(self):
    template = self.template_var.get()

    # For file-based templates ('clone', 'custom') the file defines the shape;
    # otherwise the size does.
    file_based = template in FILE_TEMPLATES
    if template == 'clone':
      path = self.file_var.get().strip().strip('"')
      base = os.path.basename(path) if path else '(no file chosen)'
      if base.lower().endswith('.puz'):
        base = base[:-len('.puz')]
      self.choice_var.set(f'Level: {base}')
    elif template == 'custom':
      path = self.file_var.get().strip().strip('"')
      base = os.path.basename(path) if path else '(no shape chosen)'
      if base.lower().endswith('.json'):
        base = base[:-len('.json')]
      self.choice_var.set(f'Custom: {base}')
    else:
      info = GRID_TEMPLATES.get(template)
      self.choice_var.set(f'{info[0]} — {info[1]}' if info else template)

    self.size_spin.configure(state='disabled' if file_based else 'normal')

    # Show the depth box (in place of the size hint) only for templates that
    # take a depth argument, and only when the shape is not file-based.
    wants_depth = not file_based and template in DEPTH_TEMPLATES
    if wants_depth:
      self.size_hint_label.grid_remove()
      self.depth_label.grid(row=1, column=2, sticky='e', padx=8, pady=4)
      self.depth_spin.grid(row=1, column=3, sticky='w', padx=8, pady=4)
    else:
      self.depth_label.grid_remove()
      self.depth_spin.grid_remove()
      self.size_hint_label.grid()

    self.update_preview()

  def log_line(self, text):
    self.log.configure(state='normal')
    self.log.insert('end', text + '\n')
    lines = int(self.log.index('end-1c').split('.')[0])
    if lines > 500:
      self.log.delete('1.0', f'{lines - 500}.0')
    self.log.see('end')
    self.log.configure(state='disabled')

  def set_running(self, running):
    state_run = 'disabled' if running else 'normal'
    self.start_button.configure(state=state_run)
    self.stop_button.configure(state='normal' if running else 'disabled')
    self.choose_button.configure(state=state_run)
    for widget in (self.size_spin, self.depth_spin, self.minutes_spin, self.target_spin,
                   self.plateau_spin, self.timeout_spin, self.cap_scale):
      widget.configure(state=state_run)
    if not running:
      self.update_hint()  # re-disables the size box again when a clone is selected
      self.progress_var.set('')
      self.eta_var.set('')

  def browse(self):
    folder = filedialog.askdirectory(title='Choose Tametsi folder', initialdir=self.game_dir_var.get() or None)
    if folder:
      self.game_dir_var.set(folder)

  # -- Picker / preview -------------------------------------------------------

  def update_preview(self):
    """Show a rendering of the current selection (template shape or clone level)."""
    if not HAVE_RENDER:
      return
    img = None
    try:
      template = self.template_var.get()
      if template == 'clone':
        path = self.file_var.get().strip().strip('"')
        if path and os.path.isfile(path) and path.lower().endswith('.puz'):
          img = render.render_file(path, px=PREVIEW_PX)
      elif template == 'custom':
        path = self.file_var.get().strip().strip('"')
        if path and os.path.isfile(path) and path.lower().endswith('.json'):
          img = render.render_custom(path, px=PREVIEW_PX)
      else:
        info = GRID_TEMPLATES.get(template)
        if info:
          png = os.path.join(render.TEMPLATE_IMG_DIR, info[2])
          if os.path.isfile(png):
            img = Image.open(png)
            img.thumbnail((PREVIEW_PX, PREVIEW_PX), Image.LANCZOS)
    except Exception:  # noqa: BLE001 - a bad/missing file just means no preview
      img = None
    if img is None:
      self.preview.configure(image='')
      self._preview_image = None
      return
    self._preview_image = ImageTk.PhotoImage(img)
    self.preview.configure(image=self._preview_image)

  def _thumb(self, png_path):
    """Cached gallery thumbnail (PhotoImage) for a pre-rendered PNG, or None."""
    if png_path in self._thumb_cache:
      return self._thumb_cache[png_path]
    photo = None
    try:
      if os.path.isfile(png_path):
        img = Image.open(png_path)
        img.thumbnail((THUMB_PX, THUMB_PX), Image.LANCZOS)
        photo = ImageTk.PhotoImage(img)
    except Exception:  # noqa: BLE001 - skip thumbnails that fail to load
      photo = None
    self._thumb_cache[png_path] = photo
    return photo

  def open_picker(self):
    """A gallery of: your Custom shapes (with a button to open the level editor),
    then the board templates, then every Tametsi bonus level. Picking a template
    selects it (size still applies); picking a bonus level or a custom shape
    reuses that shape (the generator fills the mines).

    Previews need Pillow; without it the picker still opens (so the editor stays
    reachable) but shows plain text cells and hides the bonus levels (whose
    listing lives in the render module)."""
    previews = HAVE_RENDER
    if self._picker is not None and self._picker.winfo_exists():
      self._picker.lift()
      return

    win = tk.Toplevel(self.root)
    self._picker = win
    # Build the window hidden, then show it already centered, so it never flashes
    # at the top-left corner of the screen before being moved.
    win.withdraw()
    win.title('Choose a level or template')
    win.transient(self.root)
    win.protocol('WM_DELETE_WINDOW', lambda: self._close_picker())

    canvas = tk.Canvas(win, borderwidth=0, highlightthickness=0)
    scroll = ttk.Scrollbar(win, orient='vertical', command=canvas.yview)
    frame = ttk.Frame(canvas, padding=6)
    canvas.configure(yscrollcommand=scroll.set)
    canvas.pack(side='left', fill='both', expand=True)
    scroll.pack(side='right', fill='y')
    window_id = canvas.create_window((0, 0), window=frame, anchor='nw')

    frame.bind('<Configure>', lambda _e: canvas.configure(scrollregion=canvas.bbox('all')))
    canvas.bind('<Configure>', lambda e: canvas.itemconfigure(window_id, width=e.width))

    def on_wheel(event):
      # bind_all is application-wide, so without this guard the wheel would
      # scroll the picker even while the pointer is over another window (e.g.
      # the level editor, a separate Toplevel). Only scroll when the pointer is
      # actually over the picker.
      widget = win.winfo_containing(event.x_root, event.y_root)
      if widget is None or widget.winfo_toplevel() is not win:
        return
      canvas.yview_scroll(int(-event.delta / 120), 'units')
    canvas.bind_all('<MouseWheel>', on_wheel)
    win.bind('<Destroy>', lambda e: canvas.unbind_all('<MouseWheel>') if e.widget is win else None)

    columns = 4
    for i in range(columns):
      frame.columnconfigure(i, weight=1)

    row = 0

    # Custom section at the very top. The "Open level editor" button sits inline
    # in the heading; any saved custom shapes follow below it (empty by default),
    # so the first shape lines up under the heading like the other sections do.
    row = self._picker_header(frame, row, 'Custom', columns,
                              button=('➕ Open level editor…', self.open_editor))
    if custom_levels.list_shapes():
      ttk.Label(frame, text='Tip: right-click a custom shape to edit or delete it.',
                foreground='#888').grid(
        row=row, column=0, columnspan=columns, sticky='w', padx=4, pady=(0, 2))
      row += 1
    custom_cells = []
    for name, json_path in custom_levels.list_shapes():
      thumb = None
      if previews:
        try:
          thumb = self._thumb(render.ensure_custom_render(name, json_path))
        except Exception:  # noqa: BLE001 - a bad shape just shows without a thumbnail
          thumb = None
      custom_cells.append(
        (name, thumb, lambda n=name, p=json_path: self.select_custom(n, p),
         lambda e, n=name: self._custom_context_menu(e, n)))
    row = self._picker_cells(frame, row, custom_cells, columns)

    ttk.Separator(frame, orient='horizontal').grid(
      row=row, column=0, columnspan=columns, sticky='ew', pady=10)
    row += 1

    # Board templates.
    row = self._picker_header(frame, row, 'Templates (size adjustable)', columns)
    template_cells = []
    for name, (label, _hint, img_file) in GRID_TEMPLATES.items():
      thumb = None
      if previews:
        thumb = self._thumb(os.path.join(render.TEMPLATE_IMG_DIR, img_file))
      template_cells.append(
        (label, thumb, lambda n=name: self.select_template(n)))
    row = self._picker_cells(frame, row, template_cells, columns)

    # Separator, then the Tametsi bonus levels below it (previews only - the
    # listing lives in the render module, which needs Pillow to import).
    ttk.Separator(frame, orient='horizontal').grid(
      row=row, column=0, columnspan=columns, sticky='ew', pady=10)
    row += 1

    row = self._picker_header(frame, row, 'Tametsi bonus levels', columns)
    bonus = render.list_bonus_puzzles() if previews else []
    if not bonus:
      note = ('No bonus levels were found.' if previews
              else 'Previews need Pillow ("pip install Pillow") - bonus levels hidden.')
      ttk.Label(frame, text=note).grid(row=row, column=0, columnspan=columns, pady=6)
    else:
      bonus_cells = []
      for name, puz_path in bonus:
        png = render.ensure_render(name, puz_path)
        bonus_cells.append(
          (name, self._thumb(png),
           lambda n=name, p=puz_path: self.select_bonus(n, p)))
      self._picker_cells(frame, row, bonus_cells, columns)

    self._center_picker(win, 600, 560)
    win.deiconify()  # now show it, already centered

  def _center_picker(self, win, width, height):
    """Place `win` centered over the main window, on whichever monitor it is on.

    winfo_rootx/rooty are virtual-desktop coordinates, so they stay correct on a
    secondary monitor (where they can be negative or large); we must not clamp
    them to 0, which would snap the window back onto the primary screen.
    """
    self.root.update_idletasks()
    x = self.root.winfo_rootx() + (self.root.winfo_width() - width) // 2
    y = self.root.winfo_rooty() + (self.root.winfo_height() - height) // 2
    win.geometry(f'{width}x{height}+{x}+{y}')

  def _picker_header(self, frame, row, text, columns, button=None):
    """Place a bold section header spanning all columns; return the next row.

    `button`, if given, is a (label, callback) pair shown inline to the right of
    the heading text (used for the Custom section's "Open level editor" button),
    so the section's first cell starts directly below the heading like the other
    sections."""
    header = ttk.Frame(frame)
    header.grid(row=row, column=0, columnspan=columns, sticky='w', padx=4, pady=(4, 2))
    ttk.Label(header, text=text, font=('TkDefaultFont', 11, 'bold')).pack(side='left')
    if button is not None:
      label, callback = button
      ttk.Button(header, text=label, command=callback).pack(side='left', padx=(10, 0))
    return row + 1

  def _picker_cells(self, frame, start_row, cells, columns):
    """Grid picker cells; return the next free row.

    Each cell is (label, photo, callback) or, optionally, a 4th element
    on_right(event) - a right-click handler (used by Custom shapes for their
    Edit/Delete context menu)."""
    for index, cell_spec in enumerate(cells):
      label, photo, callback = cell_spec[:3]
      on_right = cell_spec[3] if len(cell_spec) > 3 else None
      cell = ttk.Frame(frame, padding=4)
      cell.grid(row=start_row + index // columns, column=index % columns,
                sticky='n', padx=4, pady=6)

      img_label = ttk.Label(cell, image=photo if photo else '', cursor='hand2')
      img_label.image = photo  # keep a reference
      img_label.pack()
      text_label = ttk.Label(cell, text=label, wraplength=THUMB_PX + 20,
                             justify='center', cursor='hand2')
      text_label.pack()

      for widget in (img_label, text_label):
        widget.bind('<Button-1>', lambda _e, cb=callback: cb())
        if on_right is not None:
          widget.bind('<Button-3>', on_right)

    rows = (len(cells) + columns - 1) // columns
    return start_row + rows

  def select_template(self, name):
    self.template_var.set(name)
    self.file_var.set('')
    self.update_hint()
    # Keep the picker open so the user can keep browsing/reselecting; they close
    # it themselves when done.

  def select_bonus(self, name, puz_path):
    self.template_var.set('clone')
    self.file_var.set(os.path.abspath(puz_path))
    self.update_hint()
    # Keep the picker open (see select_template).

  def select_custom(self, name, json_path):
    self.template_var.set('custom')
    self.file_var.set(os.path.abspath(json_path))
    self.update_hint()
    # Keep the picker open (see select_template).

  def _custom_context_menu(self, event, name):
    """Right-click on a Custom shape: offer Edit (reopen in the editor) or Delete."""
    menu = tk.Menu(self._picker or self.root, tearoff=0)
    menu.add_command(label='Edit…', command=lambda: self.edit_custom(name))
    menu.add_command(label='Delete', command=lambda: self.delete_custom(name))
    try:
      menu.tk_popup(event.x_root, event.y_root)
    finally:
      menu.grab_release()

  def edit_custom(self, name):
    """Reopen a saved custom shape in the level editor to keep working on it."""
    self.open_editor(edit_name=name)

  def delete_custom(self, name):
    """Delete a saved custom shape (with confirmation) and refresh the picker."""
    if not self._ask_yes_no(
        'Delete custom shape',
        f'Delete the custom shape "{name}"? This cannot be undone.',
        over=self._picker or self.root):
      return
    try:
      custom_levels.delete_shape(name)
    except (OSError, ValueError) as error:
      self._show_message('Delete failed', str(error),
                         over=self._picker or self.root)
      return
    self._thumb_cache.pop(custom_levels.render_path_for(name), None)
    # If the deleted shape was the current selection, clear it.
    template = self.template_var.get()
    if template == 'custom' and os.path.abspath(self.file_var.get()) == \
        os.path.abspath(custom_levels.shape_path(name)):
      self.file_var.set('')
      self.update_hint()
    # Rebuild the picker so the removed shape disappears from the gallery.
    self._close_picker()
    self.open_picker()

  def open_editor(self, edit_name=None):
    """Open the level editor in its own window. Used by the picker's Custom button
    and by the Edit entry of a custom shape's right-click menu (edit_name set).

    The picker stays open behind the editor so the editor can center over it. The
    editor is still owned by the main window (not the picker), because the save
    flow closes the picker while the editor is finishing.

    Only one editor instance is allowed at a time. If one is already open for the
    same shape (the user clicks Edit again on the shape being edited, or reopens
    the same new/unsaved editor), bring that window to the front instead of
    opening another. If it is open for a different shape, close it and open a
    fresh editor on the requested one, first asking to confirm if that editor
    has unsaved changes."""
    if self._editor is not None and self._editor.winfo_exists():
      # Bring the existing editor forward first, whether we keep it (same shape)
      # or are about to confirm replacing it (different shape).
      self._editor.deiconify()
      self._editor.lift()
      self._editor.focus_force()
      if self._editor.edit_name == edit_name:
        return
      # A different shape was requested: replace the open editor with a new one,
      # but keep it if it has unsaved work the user does not want to discard.
      if not self._editor.confirm_discard():
        return
      self._editor.destroy()
    try:
      import editor
    except Exception as error:  # noqa: BLE001 - surface an import problem in the window
      self._show_message('Editor unavailable', str(error),
                         over=self._picker or self.root)
      return
    center_over = self._picker if (self._picker is not None
                                   and self._picker.winfo_exists()) else None
    win = editor.LevelEditor(self.root, on_saved=self._on_custom_saved,
                             edit_name=edit_name, center_over=center_over)
    self._editor = win
    win.bind('<Destroy>',
             lambda e, w=win: setattr(self, '_editor', None) if e.widget is w else None)

  def _on_custom_saved(self, name, json_path):
    """After the editor saves a shape, select it as the current level."""
    self._thumb_cache.pop(custom_levels.render_path_for(name), None)
    self.select_custom(name, json_path)

  def _close_picker(self):
    if self._picker is not None:
      try:
        self._picker.destroy()
      except tk.TclError:
        pass
      self._picker = None

  def save_settings(self):
    save_config(dict(
      template=self.template_var.get(),
      size=self._int(self.size_var, 5),
      depth=self._int(self.depth_var, 1),
      clone_file=self.file_var.get(),
      minutes=self._int(self.minutes_var, 0),
      target=self._int(self.target_var, 0),
      plateau=self._float(self.plateau_var, 0.0),
      solve_timeout=self._float(self.solve_timeout_var, 5.0),
      cap=self._int(self.cap_var, 3),
      game_dir=self.game_dir_var.get(),
      copy=self.copy_var.get(),
    ))

  @staticmethod
  def _int(var, default):
    try:
      return int(var.get())
    except (tk.TclError, ValueError):
      return default

  @staticmethod
  def _float(var, default):
    try:
      return float(var.get())
    except (tk.TclError, ValueError):
      return default

  def refresh_tree(self):
    selected = self.tree.selection()
    self.tree.delete(*self.tree.get_children())
    order = sorted(range(len(self.results)), key=lambda i: -self.results[i]['score'])
    # iids stay equal to the index in self.results, so hiding rows does not
    # disturb which result a selection maps to in on_write.
    visible = []
    for index in order:
      result = self.results[index]
      if self.only_positive_var.get() and result['score'] <= 0:
        continue
      visible.append(index)
      pattern = result['pattern']
      shown = pattern if len(pattern) <= 70 else pattern[:67] + '…'
      score = f"{result['score']:g}"
      self.tree.insert('', 'end', iid=str(index), values=(score, result['round'], shown))

    if selected and self.tree.exists(selected[0]):
      self.tree.selection_set(selected[0])
    elif visible:
      self.tree.selection_set(str(visible[0]))
    self.write_button.configure(state='normal' if visible else 'disabled')

  # -- Actions ----------------------------------------------------------------

  def on_start(self):
    template = self.template_var.get()

    if template in FILE_TEMPLATES:
      # for file-based templates ('clone', 'custom') the file path replaces the size
      size = self.file_var.get().strip().strip('"')
      if not os.path.isfile(size):
        what = 'custom shape' if template == 'custom' else '.puz file'
        self._show_message('File missing', f'Please choose an existing {what} first.')
        return
      size = os.path.abspath(size)
    else:
      size = self._int(self.size_var, 0)
      if size < 2:
        self._show_message('Invalid size', 'Please enter a size of at least 2.')
        return

    # Templates in DEPTH_TEMPLATES take a second argument; file-based ones never do.
    depth = None
    if template not in FILE_TEMPLATES and template in DEPTH_TEMPLATES:
      depth = max(1, self._int(self.depth_var, 1))

    self.limit_seconds = max(0, self._int(self.minutes_var, 0)) * 60
    self.target_score = max(0, self._int(self.target_var, 0))
    self.save_settings()

    self.results = []
    self.refresh_tree()
    self.run_info = (template, size, depth)
    self.stop_reason = ''
    self.started_at = time.time()
    self.last_string_at = self.started_at
    self.string_intervals = []

    self.runner = GeneratorRunner(
      template, size, self.events, depth,
      max_refine=self._int(self.cap_var, 3), refine_eps=self._float(self.plateau_var, 0.0),
      solve_timeout=self._float(self.solve_timeout_var, 5.0))
    try:
      self.runner.start()
    except OSError as error:
      self._show_message('Start failed', str(error))
      self.runner = None
      return

    start_desc = f'{template}, {size}' + (f', depth {depth}' if depth is not None else '')
    self.log_line(f'--- Start: {start_desc} ---')
    self.set_running(True)
    self.status_var.set('Running…')

  def on_stop(self):
    if self.runner and self.runner.running():
      self.stop_reason = 'Stopped manually.'
      self.runner.stop()

  def on_write(self):
    selection = self.tree.selection()
    if not selection:
      self._show_message('No level selected', 'Please select a level in the list first.')
      return
    if not self.run_info:
      return

    result = self.results[int(selection[0])]

    # Warn before creating a level the solver could not beat with logic alone.
    # The user may still accept and create it.
    if result['score'] <= 0:
      if result['score'] < 0:
        detail = 'This level is not solvable.'
      else:
        detail = 'This level is trivial — it can be solved without any logical deduction.'
      if not self._ask_yes_no('Create this level?', f'{detail}\n\nCreate it anyway?'):
        return

    template, size, depth = self.run_info
    copy = self.copy_var.get()
    game_dir = self.game_dir_var.get().strip()
    if copy and not game_dir:
      self._show_message('Game folder missing', 'Please enter the Tametsi folder or turn off copying.')
      return

    self.save_settings()
    self.write_button.configure(state='disabled')
    self.status_var.set('Creating level…')
    threading.Thread(
      target=self._write_worker,
      args=(template, result['pattern'], size, depth, game_dir if copy else None),
      daemon=True,
    ).start()

  def _write_worker(self, template, pattern, size, depth, game_dir):
    try:
      path = write_puzzle(template, pattern, size, depth)
      dest = copy_to_game(path, game_dir) if game_dir else None
      self.events.put(('written', path, dest))
    except Exception as error:  # noqa: BLE001 - errors should show up in the window
      self.events.put(('error', str(error)))

  def on_close(self):
    if self.runner:
      self.runner.stop()
    self.save_settings()
    self.root.destroy()

  # -- Event loop -------------------------------------------------------------

  def poll(self):
    try:
      while True:
        self.handle(self.events.get_nowait())
    except queue.Empty:
      pass

    # Redraw the list at most once per tick, after the whole event burst is in.
    if self._tree_dirty:
      self._tree_dirty = False
      self.refresh_tree()

    running = self.runner is not None and self.runner.running()
    if running:
      elapsed = time.time() - self.started_at
      best = max((r['score'] for r in self.results), default=None)
      best_text = f', best score: {best:g}' if best is not None else ''
      self.status_var.set(f'Running… {int(elapsed // 60):02d}:{int(elapsed % 60):02d}{best_text}')

      # Time-based estimate: how far the current interval has run compared with
      # the average gap between the last few strings. Capped at 99% so it never
      # claims to be done while we are still waiting.
      if self.string_intervals:
        average = sum(self.string_intervals) / len(self.string_intervals)
        since = time.time() - self.last_string_at
        percent = min(99, int(since / average * 100)) if average > 0 else 0
        self.eta_var.set(f'Estimate: {percent}%')

      if self.limit_seconds and elapsed >= self.limit_seconds and not self.runner.stopped:
        self.stop_reason = 'Time limit reached.'
        self.runner.stop()

    self.root.after(200, self.poll)

  def _modal(self, title, message, buttons=(('OK', None),), default_index=0,
             over=None):
    """A small modal dialog centered over its parent window (not the screen).

    Thin wrapper over the shared modal.show_modal (the same implementation the
    level editor uses). `over` is the window to center on and defaults to the
    main window; pass the picker for dialogs raised while it is open. The wait is
    anchored on the main window so it still returns if `over` is destroyed while
    the dialog is open."""
    parent = over if over is not None else self.root
    try:
      if not parent.winfo_exists():
        parent = self.root
    except tk.TclError:
      parent = self.root
    return modal.show_modal(parent, title, message, buttons, default_index,
                            wait_with=self.root)

  def _show_message(self, title, message, over=None):
    """Modal information / error dialog centered over its parent window."""
    self._modal(title, message, over=over)

  def _ask_yes_no(self, title, message, over=None):
    """Modal Yes/No question centered over its parent window; returns True/False."""
    return self._modal(title, message, [('Yes', True), ('No', False)], over=over)

  def handle(self, event):
    kind = event[0]

    if kind == 'line':
      self.log_line(event[1])

    elif kind == 'progress':
      _, stage, done, total = event
      percent = int(done * 100 / total) if total else 0
      label = {'trials': 'Trials', 'refine': 'Refining'}.get(stage, stage)
      self.progress_var.set(f'{label}: {percent}%')

    elif kind == 'result':
      _, round_num, pattern, score, produced_at = event

      # Every candidate string marks the end of one "search interval"; keep the
      # recent gaps so poll() can turn the elapsed time into an estimated %.
      # produced_at is stamped in the reader thread (see _read), not now.
      interval = produced_at - self.last_string_at
      self.last_string_at = produced_at
      if interval > 0:
        self.string_intervals.append(interval)
        if len(self.string_intervals) > 10:
          self.string_intervals.pop(0)

      # Show every candidate string the generator reports, including trivial
      # ones (score 0) and unsolvable ones (score -1).
      if not any(r['pattern'] == pattern for r in self.results):
        self.results.append(dict(round=round_num, pattern=pattern, score=score))
        if len(self.results) > MAX_RESULTS:
          # Drop the lowest-scoring entry so the list stays bounded (and the
          # best levels are kept) on long runs that report many candidates.
          worst = min(range(len(self.results)), key=lambda i: self.results[i]['score'])
          self.results.pop(worst)
        # Redraw is batched to once per poll tick (see poll), so a burst of
        # candidates does not trigger one full tree rebuild each.
        self._tree_dirty = True
      if self.target_score and score >= self.target_score and self.runner and not self.runner.stopped:
        self.stop_reason = f'Target score {self.target_score} reached.'
        self.runner.stop()

    elif kind == 'done':
      _, code, stopped = event
      self.set_running(False)
      if stopped:
        self.status_var.set(f'{self.stop_reason or "Stopped."} {len(self.results)} levels found.')
      else:
        self.status_var.set(f'Generator finished (code {code}). See the output box for details.')
        if code:
          self._show_message('Generator error', 'The generator exited unexpectedly. See the "Output" box for details.')

    elif kind == 'written':
      _, path, dest = event
      self.write_button.configure(state='normal')
      if dest:
        self.log_line(f'Level copied to: {dest}')
        self.status_var.set('Level created and copied. Restart Tametsi.')
        self._show_message('Done', f'The level was copied to\n{dest}\n\nRestart Tametsi to see it.')
      else:
        self.log_line(f'Level saved: {path}')
        self.status_var.set('Level created.')
        self._show_message('Done', f'The level was saved:\n{path}')

    elif kind == 'error':
      self.write_button.configure(state='normal')
      self.status_var.set('Error while creating the level.')
      self.log_line(event[1])
      self._show_message('Error', event[1])


def main():
  if tk is None:
    print('tkinter is not installed. On Windows it is part of the normal Python installation; '
          'on Linux: sudo apt install python3-tk')
    sys.exit(1)

  os.chdir(BASE_DIR)
  root = tk.Tk()
  App(root)
  root.mainloop()


if __name__ == '__main__':
  main()

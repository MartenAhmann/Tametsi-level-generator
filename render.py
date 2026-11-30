"""
Render a Tametsi .puz level to a PNG image of its board shape.

Each tile is drawn as its real polygon (the <POLY><POINTS> of the node),
positioned at the node's <POS>. Tiles are colored by their color hint group;
tiles without one get a neutral fill, pre-revealed tiles a dimmed fill. No text
or hint numbers are drawn - this is a plain picture of the shape and colors,
which is exactly what the 'clone' template reuses.

Used both as a command-line tool (render the GUI picker thumbnails, or one
level to a PNG) and by gui.py (live previews of custom shapes and the current
selection).

Standard library only: the polygons are filled by a small pure-Python scanline
rasterizer (supersampled, then box-filtered down for smooth edges) and written
as PNG with zlib. Tk (8.6+) can show the PNG bytes directly, see Image.photo().

Usage:
  python render.py                 # GUI picker thumbnails of bonus levels + templates
  python render.py path/to/file.puz [out.png]   # one level, 512 px
"""

import base64
import math
import os
import struct
import sys
import zlib

from loader import extract
import custom_levels

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BONUS_DIR = os.path.join(BASE_DIR, 'Tametsi Bonus puzzles')
# Picker thumbnails for the GUI, rendered once by `python render.py` and checked
# in, so the GUI only has to read them.
BONUS_THUMB_DIR = os.path.join(BASE_DIR, 'Tametsi Bonus Puzzle Images')
TEMPLATE_THUMB_DIR = os.path.join(BASE_DIR, 'Template Images')
THUMB_PX = 104

# Display order for the bonus levels in the GUI picker, by file stem (the .puz
# name without extension). Any bonus file not listed here is appended after
# these, sorted alphabetically.
BONUS_ORDER = [
  'Jellyfish', 'Squiddy', 'Stingray',
  'TMI_ Green', 'TMI_ Red', 'TMI_ Blue',
  'Girih I', 'Girih II', 'Girih III',
  'Daisy Chain', 'Blue Chips', 'D20',
  'Lattice I', 'Lattice II', 'Lattice III',
  'Tabs', 'Cyclone', 'Tatters',
  'Combination Lock IV', 'Combination Lock V', 'Combination Lock VI',
  'Hex Ring III', 'Tangle', 'Dither', 'Waffle', 'Windmill II', 'Warp Zone',
  'Circuit I', 'Circuit II', 'Circuit III',
  'Stacks', 'Diverging Roads', 'Reticle', 'No-Ambition Clock',
  'Action Link Combo', 'Click Boom Nation', 'Triad', 'Waves', 'Fingerprint',
  'Parcel', 'Not a Knot', 'Menger Sponge', 'Saddle', 'Unsafe Crossing',
  "Tubes' Revenge", 'Binary Star', 'Reactor Core', 'Solar Flair',
  'Slings and Arrows', 'Stitches', 'Alas', 'Spur', 'Wrong Triangle',
  'Apologies to Mondrian', 'Propeller', 'Capacity', 'Interlocked',
  'Satellite', 'Mandala', 'Weave',
]

# Background and tile colors (roughly matching Tametsi's palette).
BACKGROUND = (30, 30, 40)
NEUTRAL_TILE = (90, 101, 117)
REVEALED_TILE = (42, 47, 58)

COLOR_MAP = {
  'RED': (214, 69, 69),
  'ORANGE': (224, 138, 46),
  'YELLOW': (227, 197, 58),
  'GREEN': (79, 166, 91),
  'BLUE': (74, 120, 214),
  'INDIGO': (63, 79, 160),
  'VIOLET': (138, 79, 208),
  'PINK': (216, 115, 176),
}

SUPERSAMPLE = 3  # draw big, then shrink down for smooth (anti-aliased) edges


class Image:
  """A finished RGB picture: `width` x `height` with packed `rgb` bytes.

  Minimal stand-in for the few PIL.Image features this project used: save it as
  PNG, get the PNG bytes, or turn it into a tkinter PhotoImage."""

  def __init__(self, width, height, rgb):
    self.width = width
    self.height = height
    self.rgb = bytes(rgb)

  def png_bytes(self):
    stride = self.width * 3
    raw = b''.join(b'\x00' + self.rgb[y * stride:(y + 1) * stride]
                   for y in range(self.height))

    def chunk(kind, data):
      return (struct.pack('>I', len(data)) + kind + data
              + struct.pack('>I', zlib.crc32(kind + data) & 0xffffffff))

    header = struct.pack('>IIBBBBB', self.width, self.height, 8, 2, 0, 0, 0)
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', header)
            + chunk(b'IDAT', zlib.compress(raw, 9)) + chunk(b'IEND', b''))

  def save(self, path):
    with open(path, 'wb') as f:
      f.write(self.png_bytes())

  def photo(self, master=None):
    """A tkinter.PhotoImage of this picture (Tk 8.6+ reads PNG natively)."""
    import tkinter
    return tkinter.PhotoImage(master=master, format='png',
                              data=base64.b64encode(self.png_bytes()))


def _inset(verts, amount):
  """Shrink a polygon about its centroid so its edges move in by ~`amount`.

  Stands in for the background-colored outline PIL used to draw around each
  tile, which kept a thin gap between neighboring tiles."""
  n = len(verts)
  cx = sum(x for x, _y in verts) / n
  cy = sum(y for _x, y in verts) / n
  apothem = float('inf')  # closest edge to the centroid
  for i in range(n):
    (x0, y0), (x1, y1) = verts[i], verts[(i + 1) % n]
    length = math.hypot(x1 - x0, y1 - y0)
    if length > 0:
      apothem = min(apothem, abs((x1 - x0) * (y0 - cy) - (x0 - cx) * (y1 - y0)) / length)
  if not apothem or apothem == float('inf'):
    return verts
  factor = max(0.0, 1 - amount / apothem)
  return [(cx + (x - cx) * factor, cy + (y - cy) * factor) for x, y in verts]


def _fill_polygon(rows, verts, value):
  """Scanline-fill a polygon (even-odd rule) into `rows` (bytearrays of palette
  indices), sampling each pixel at its center."""
  height = len(rows)
  width = len(rows[0])
  fill = bytes([value]) * width
  edges = []
  for i in range(len(verts)):
    (x0, y0), (x1, y1) = verts[i], verts[(i + 1) % len(verts)]
    if y0 != y1:
      edges.append((x0, y0, x1, y1))
  if not edges:
    return
  top = max(0, math.ceil(min(y for _x, y in verts) - 0.5))
  bottom = min(height - 1, math.floor(max(y for _x, y in verts) - 0.5))
  for py in range(top, bottom + 1):
    sy = py + 0.5
    xs = []
    for x0, y0, x1, y1 in edges:
      if (y0 <= sy < y1) or (y1 <= sy < y0):
        xs.append(x0 + (sy - y0) * (x1 - x0) / (y1 - y0))
    xs.sort()
    row = rows[py]
    for k in range(0, len(xs) - 1, 2):
      a = max(0, math.ceil(xs[k] - 0.5))
      b = min(width, math.ceil(xs[k + 1] - 0.5))
      if b > a:
        row[a:b] = fill[:b - a]


def _downsample(rows, px, ss, palette):
  """Box-filter `ss` x `ss` blocks of palette indices down to packed RGB."""
  out = bytearray()
  n = ss * ss
  solid = [bytes(c) for c in palette]
  for j in range(px):
    band = rows[j * ss:(j + 1) * ss]
    flat = band[0] if all(r == band[0] for r in band) else None
    for i in range(px):
      a = i * ss
      if flat is not None:
        block = flat[a:a + ss]
        if block.count(block[0]) == ss:
          out += solid[block[0]]
          continue
        block = block * ss
      else:
        block = b''.join(r[a:a + ss] for r in band)
        if block.count(block[0]) == n:
          out += solid[block[0]]
          continue
      r = g = b = 0
      for index in set(block):
        count = block.count(index)
        cr, cg, cb = palette[index]
        r += cr * count
        g += cg * count
        b += cb * count
      out += bytes(((r + n // 2) // n, (g + n // 2) // n, (b + n // 2) // n))
  return out


def _floats(value):
  # extract() returns <POS> already split into a list, but <POINTS> as a string.
  # Template render functions (templater.py) hand positions over as tuples.
  parts = value if isinstance(value, (list, tuple)) else value.split(',')
  return [float(p) for p in parts if p != '']


def build_polygons(data):
  """Turn extracted node data into (vertices, fill_color) pairs and a bounding box."""
  # node id -> color name (from the color hints)
  node_color = {}
  for color in data.get('colors', []):
    rgb = COLOR_MAP.get(str(color.get('color', '')).upper())
    if rgb is None:
      continue
    for cid in color['ids']:
      node_color[cid] = rgb

  polygons = []
  min_x = min_y = float('inf')
  max_x = max_y = float('-inf')

  for node in data['nodes']:
    pos = _floats(node['position'])
    pts = _floats(node['points'])
    if len(pos) < 2 or len(pts) < 6:  # need a center and at least a triangle
      continue

    cx, cy = pos[0], pos[1]
    verts = [(cx + pts[i], cy + pts[i + 1]) for i in range(0, len(pts) - 1, 2)]

    if node.get('revealed'):
      fill = REVEALED_TILE
    else:
      fill = node_color.get(node['id'], NEUTRAL_TILE)

    polygons.append((verts, fill))
    for vx, vy in verts:
      min_x, min_y = min(min_x, vx), min(min_y, vy)
      max_x, max_y = max(max_x, vx), max(max_y, vy)

  return polygons, (min_x, min_y, max_x, max_y)


def render_contents(contents, px=512):
  """Render puzzle file contents to a square Image of side `px`."""
  return render_data(extract(contents), px=px)


def render_data(data, px=512):
  """Render already-parsed node/color data (as from extract() or a template
  render function) to a square Image of side `px`."""
  polygons, (min_x, min_y, max_x, max_y) = build_polygons(data)

  if not polygons:
    return Image(px, px, bytes(BACKGROUND) * (px * px))

  span_x = max(max_x - min_x, 1e-6)
  span_y = max(max_y - min_y, 1e-6)
  span = max(span_x, span_y)

  big = px * SUPERSAMPLE
  pad = big * 0.04
  scale = (big - 2 * pad) / span
  # center the shape in the square
  off_x = pad + (big - 2 * pad - span_x * scale) / 2
  off_y = pad + (big - 2 * pad - span_y * scale) / 2

  # Index 0 of the palette is the background; every tile fill gets its own index.
  palette = [BACKGROUND]
  index_of = {BACKGROUND: 0}
  rows = [bytearray(big) for _ in range(big)]
  stroke = max(1, round(big / px))

  for verts, fill in polygons:
    if fill not in index_of:
      index_of[fill] = len(palette)
      palette.append(fill)
    scaled = [(off_x + (vx - min_x) * scale, off_y + (vy - min_y) * scale) for vx, vy in verts]
    _fill_polygon(rows, _inset(scaled, stroke * 0.75), index_of[fill])

  return Image(px, px, _downsample(rows, px, SUPERSAMPLE, palette))


def render_file(puz_path, out_path=None, px=512):
  with open(puz_path, encoding='utf-8') as f:
    contents = f.read()
  img = render_contents(contents, px=px)
  if out_path:
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    img.save(out_path)
  return img


def custom_shape_data(shape):
  """Build render-data (nodes + color hints) for a custom editor shape dict.

  Draws the tiles only (square, hexagon or octagon, per the shape's `shape`
  field) - no solver, no mines - so it is fast enough for live previews while
  editing. Revealed cells get the dimmed fill (like the
  bonus-level renders), painted cells their color's fill, everything else the
  neutral fill. `shape` is a dict as returned by custom_levels.load_shape().
  """
  tile_size = shape.get('tile_size', custom_levels.DEFAULT_TILE_SIZE)
  kind = shape.get('shape', 'square')
  cells = [(c['x'], c['y'], c.get('revealed', False), c.get('color'))
           for c in shape['cells']]
  if not cells:
    return dict(nodes=[], colors=[])

  if kind == 'octagon':
    # Octagons on an (x, y) grid plus the auto-generated square connectors
    # (one diamond wherever four octagons meet); mirrors _masked_octagon_grid
    # in templater.py. A connector can carry a color and/or start-revealed
    # override (stored under the shape's `connectors` key).
    return _octagon_shape_data(cells, tile_size, shape.get('connectors', []))

  if kind == 'hexagon':
    # Pointy-top hexagons from axial (q, r); mirrors _masked_hex_grid in
    # templater.py (and render_data re-normalises the positions).
    R = float(tile_size)
    sqrt3 = 3 ** 0.5
    s = R * 0.93
    hxv = sqrt3 / 2 * s
    points = '{},{},{},{},{},{},{},{},{},{},{},{}'.format(
      0, s, -hxv, s / 2, -hxv, -s / 2, 0, -s, hxv, -s / 2, hxv, s / 2)
    position_of = lambda q, r: (sqrt3 * R * (q + r / 2.0), 1.5 * R * r)
  else:
    min_x = min(x for x, _y, _r, _c in cells)
    min_y = min(y for _x, y, _r, _c in cells)
    half = 0.96 * tile_size / 2
    points = '-{s},-{s},{s},-{s},{s},{s},-{s},{s}'.format(s=half)
    position_of = lambda x, y: ((x - min_x) * tile_size, (y - min_y) * tile_size)

  nodes = []
  color_groups = {}
  for index, (x, y, revealed, color) in enumerate(cells):
    nodes.append(dict(
      id=index,
      neighbors=[],
      position=position_of(x, y),
      points=points,
      revealed=revealed,
    ))
    if color:
      color_groups.setdefault(str(color).upper(), []).append(index)
  colors = [dict(ids=color_groups[name], color=name, is_dark=False)
            for name in sorted(color_groups)]
  return dict(nodes=nodes, colors=colors)


def _octagon_shape_data(cells, tile_size, connectors=None):
  """Solver-free render-data for a custom octagon shape (preview only).

  `cells` is a list of (x, y, revealed, color). Draws each placed octagon plus a
  small diamond connector in every diagonal gap whose four octagons are present.
  `connectors` is the shape's optional list of {x, y, color, revealed} connector
  overrides (color and/or start-revealed), keyed by the top-left octagon (x, y)
  of the four around it.
  """
  min_x = min(x for x, _y, _r, _c in cells)
  min_y = min(y for _x, y, _r, _c in cells)
  a = tile_size / 2.0
  cut = 0.59 * a
  h = a - cut
  D = float(tile_size)
  shrink = 0.97
  sa, sh, sc = a * shrink, h * shrink, cut * shrink
  oct_points = '{},{},{},{},{},{},{},{},{},{},{},{},{},{},{},{}'.format(
    sh, -sa, sa, -sh, sa, sh, sh, sa, -sh, sa, -sa, sh, -sa, -sh, -sh, -sa)
  sq_points = '{},{},{},{},{},{},{},{}'.format(0, -sc, sc, 0, 0, sc, -sc, 0)

  present = {(x - min_x, y - min_y) for x, y, _r, _c in cells}
  conn_color = {}
  conn_revealed = set()
  for conn in connectors or []:
    key = (conn['x'] - min_x, conn['y'] - min_y)
    name = conn.get('color')
    if name:
      conn_color[key] = str(name).upper()
    if conn.get('revealed'):
      conn_revealed.add(key)
  nodes = []
  color_groups = {}
  for index, (x, y, revealed, color) in enumerate(cells):
    nx, ny = x - min_x, y - min_y
    nodes.append(dict(
      id=index, neighbors=[], position=(nx * D, ny * D),
      points=oct_points, revealed=revealed))
    if color:
      color_groups.setdefault(str(color).upper(), []).append(index)

  cid = len(cells)
  for (nx, ny) in sorted(present, key=lambda xy: (xy[1], xy[0])):
    if (nx + 1, ny) in present and (nx, ny + 1) in present and (nx + 1, ny + 1) in present:
      nodes.append(dict(
        id=cid, neighbors=[], position=(nx * D + a, ny * D + a),
        points=sq_points, revealed=(nx, ny) in conn_revealed))
      name = conn_color.get((nx, ny))
      if name:
        color_groups.setdefault(name, []).append(cid)
      cid += 1

  colors = [dict(ids=color_groups[name], color=name, is_dark=False)
            for name in sorted(color_groups)]
  return dict(nodes=nodes, colors=colors)


def render_custom(json_path, px=512):
  """Render a saved custom shape file to a square Image of side `px`."""
  return render_data(custom_shape_data(custom_levels.load_shape(json_path)), px=px)


def render_source(source, px=512):
  """Render `source` to a square Image of side `px`, or None if it has no shape.

  `source` is a .puz file (bonus level / clone), a .json custom shape, or the
  generator name of a board template."""
  lower = source.lower()
  if lower.endswith('.puz'):
    return render_file(source, px=px)
  if lower.endswith('.json'):
    return render_custom(source, px=px)
  return render_template_preview(source, px=px)


def list_bonus_puzzles():
  """Sorted list of (name, puz_path) for every .puz file in the bonus folder.

  These are the curated 'Tametsi Bonus puzzles'. Their picker thumbnails live in
  BONUS_THUMB_DIR ('Tametsi Bonus Puzzle Images'), i.e. bonus_thumb_path(name).

  Ordered by BONUS_ORDER; any file not listed there is appended afterwards,
  sorted alphabetically.
  """
  if not os.path.isdir(BONUS_DIR):
    return []
  names = [os.path.splitext(f)[0] for f in os.listdir(BONUS_DIR)
           if f.lower().endswith('.puz')]
  rank = {name: i for i, name in enumerate(BONUS_ORDER)}
  names.sort(key=lambda n: (rank.get(n, len(rank)), n))
  return [(n, os.path.join(BONUS_DIR, n + '.puz')) for n in names]


def bonus_thumb_path(name):
  """The checked-in picker thumbnail of the bonus level called `name`."""
  return os.path.join(BONUS_THUMB_DIR, name + '.png')


def template_thumb_path(name):
  """The checked-in picker thumbnail of a board template (by generator name)."""
  return os.path.join(TEMPLATE_THUMB_DIR, name + '.png')


def render_thumbnails(px=THUMB_PX):
  """Write the GUI picker thumbnails of every bonus level and board template.

  The GUI only reads these files, so re-run this (and commit the result) when a
  bonus level, a template shape or the drawing code changes."""
  import templater  # local import: this pulls in the solver, only needed here

  jobs = [(puz, bonus_thumb_path(name)) for name, puz in list_bonus_puzzles()]
  jobs += [(name, template_thumb_path(name))
           for name, entry in templater.TEMPLATES.items()
           if entry['preview_args'] is not None]
  os.makedirs(BONUS_THUMB_DIR, exist_ok=True)
  os.makedirs(TEMPLATE_THUMB_DIR, exist_ok=True)
  for source, out in jobs:
    try:
      render_source(source, px=px).save(out)
      print('rendered', out)
    except Exception as error:  # noqa: BLE001 - keep going, report the bad one
      print('FAILED', source, '-', error)
  return len(jobs)


def template_data(name):
  """Render-data for one board template (by its generator name), drawn with its
  preview_args and an all-'.' layout. None if it has no fixed preview shape.

  The mine layout does not affect the drawn shape (only tiles and color regions
  are drawn), so the all-'.' layout just yields the node geometry and color
  groups. 'clone' and 'custom' declare no preview_args (no fixed shape)."""
  import templater  # local import: this pulls in the solver, only needed here

  entry = templater.TEMPLATES.get(name)
  if entry is None or entry['preview_args'] is None:
    return None
  args = entry['preview_args']
  num = templater.make_template(name, *args)['num']
  return templater.render_template(name, '.' * num, *args)


def render_template_preview(name, px=512):
  """Render one board template's preview shape to a square Image (or None)."""
  data = template_data(name)
  return None if data is None else render_data(data, px=px)


def main():
  if len(sys.argv) > 1 and sys.argv[1].startswith('-'):
    print(__doc__.split('Usage:')[1].rstrip())
    sys.exit(f'unknown option: {sys.argv[1]}')
  if len(sys.argv) > 1:
    src = sys.argv[1]
    out = sys.argv[2] if len(sys.argv) > 2 else os.path.splitext(src)[0] + '.png'
    render_file(src, out)
    print('rendered', out)
  else:
    count = render_thumbnails()
    print(f'done: {count} thumbnails')


if __name__ == '__main__':
  main()

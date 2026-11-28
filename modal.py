"""A small modal dialog centered over its parent window (not the screen).

Shared by the level editor and the main GUI so there is a single centered-modal
implementation (CLAUDE.md GUI conventions: "Reuse it for new dialogs"). Pure
tkinter - no Pillow, solver or other heavy dependency.

The native tk message boxes ignore the parent position on some systems and pop
up at the monitor center, so we draw our own and place it over `parent` with the
withdraw -> compute-from-parent -> deiconify dance. Coordinates are not clamped
to >= 0, so a secondary monitor at negative coordinates still works.
"""

import tkinter as tk
from tkinter import ttk


def show_modal(parent, title, message, buttons=(('OK', None),), default_index=0,
               wait_with=None):
  """Show a modal dialog centered over `parent`; return the chosen button value.

  `buttons` is a sequence of (label, value); the last button's value is returned
  if the window is just closed (WM close or Escape). `wait_with` is the widget
  whose event loop waits for the dialog and defaults to `parent`; the GUI passes
  its root window so the wait still returns if the parent it centered on (e.g. the
  picker) is destroyed while the dialog is open.
  """
  result = {'value': buttons[-1][1]}
  dlg = tk.Toplevel(parent)
  dlg.withdraw()
  dlg.title(title)
  dlg.transient(parent)
  dlg.resizable(False, False)

  frame = ttk.Frame(dlg, padding=16)
  frame.pack(fill='both', expand=True)
  ttk.Label(frame, text=message, wraplength=360, justify='left').pack(
    anchor='w', pady=(0, 14))
  btn_row = ttk.Frame(frame)
  btn_row.pack(anchor='e')

  def choose(value):
    result['value'] = value
    dlg.destroy()

  widgets = []
  for label, value in buttons:
    button = ttk.Button(btn_row, text=label, command=lambda v=value: choose(v))
    button.pack(side='left', padx=(8, 0))
    widgets.append(button)

  dlg.protocol('WM_DELETE_WINDOW', lambda: choose(buttons[-1][1]))
  dlg.bind('<Return>', lambda _e: choose(buttons[default_index][1]))
  dlg.bind('<Escape>', lambda _e: choose(buttons[-1][1]))

  dlg.update_idletasks()
  width = dlg.winfo_reqwidth()
  height = dlg.winfo_reqheight()
  try:
    parent.update_idletasks()  # make sure the parent's geometry is current
    px = parent.winfo_rootx() + (parent.winfo_width() - width) // 2
    py = parent.winfo_rooty() + (parent.winfo_height() - height) // 2
    dlg.geometry(f'{width}x{height}+{px}+{py}')
  except tk.TclError:
    pass  # no usable parent geometry; fall back to the default position
  dlg.deiconify()
  dlg.grab_set()
  widgets[default_index].focus_set()
  (wait_with if wait_with is not None else parent).wait_window(dlg)
  return result['value']

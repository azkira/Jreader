import sys

from .viewer import JsonViewer

if __name__ == "__main__":
    JsonViewer(sys.argv[1] if len(sys.argv) > 1 else None).mainloop()
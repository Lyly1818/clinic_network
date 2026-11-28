"""Per-feature hook modules, merged into hooks.py.

Each feature owns one module here (``tenancy.py``, ``audit.py``, ...) and declares its hooks as
plain module-level names, exactly as it would in hooks.py. ``merge_into`` combines them so that
parallel tasks never edit the same file:

- str and list values are combined into one list (part order: alphabetical by module name),
  the same way Frappe combines a hook declared by several apps;
- dicts are merged key by key, recursively;
- any other clash (a bool or int set twice, a dict against a list) raises an error.

App metadata (``app_name``, ``app_title``, ``required_apps``, ...) stays in hooks.py itself.

Names starting with ``_`` are private to the part and are not exported.
"""

import importlib
import pkgutil
from types import FunctionType, ModuleType


def _combine(key: str, current, new):
	if current is None:
		return new
	if isinstance(current, dict) and isinstance(new, dict):
		merged = dict(current)
		for k, v in new.items():
			merged[k] = _combine(f"{key}.{k}", merged.get(k), v)
		return merged
	if isinstance(current, list | str) and isinstance(new, list | str):
		# Frappe accepts a str or a list for a hook value; combine both into one list.
		as_list = lambda v: v if isinstance(v, list) else [v]  # noqa: E731
		return as_list(current) + as_list(new)
	raise ValueError(f"Hook {key!r} is defined more than once with values that can't be merged")


def merge_into(namespace: dict, package: str = __name__) -> None:
	"""Merge every part module of ``package`` into ``namespace`` (the hooks module's globals)."""
	pkg = importlib.import_module(package)
	for info in sorted(pkgutil.iter_modules(pkg.__path__), key=lambda m: m.name):
		module = importlib.import_module(f"{package}.{info.name}")
		for key, value in vars(module).items():
			if key.startswith("_") or isinstance(value, ModuleType | FunctionType | type):
				continue
			namespace[key] = _combine(key, namespace.get(key), value)

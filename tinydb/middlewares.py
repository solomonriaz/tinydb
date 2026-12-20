"""
Contains the :class:`base class <tinydb.middlewares.Middleware>` for
middlewares and implementations.
"""
import copy
import time
from typing import Any, Optional

from tinydb import Storage


class Middleware:
    """
    The base class for all Middlewares.

    Middlewares hook into the read/write process of TinyDB allowing you to
    extend the behaviour by adding caching, logging, ...

    Your middleware's ``__init__`` method has to call the parent class
    constructor so the middleware chain can be configured properly.
    """

    def __init__(self, storage_cls) -> None:
        self._storage_cls = storage_cls
        self.storage: Storage = None  # type: ignore

    def __call__(self, *args, **kwargs):
        """
        Create the storage instance and store it as self.storage.

        Usually a user creates a new TinyDB instance like this::

            TinyDB(storage=StorageClass)

        The storage keyword argument is used by TinyDB this way::

            self.storage = storage(*args, **kwargs)

        As we can see, ``storage(...)`` runs the constructor and returns the
        new storage instance.


        Using Middlewares, the user will call::

                                       The 'real' storage class
                                       v
            TinyDB(storage=Middleware(StorageClass))
                       ^
                       Already an instance!

        So, when running ``self.storage = storage(*args, **kwargs)`` Python
        now will call ``__call__`` and TinyDB will expect the return value to
        be the storage (or Middleware) instance. Returning the instance is
        simple, but we also got the underlying (*real*) StorageClass as an
        __init__ argument that still is not an instance.
        So, we initialize it in __call__ forwarding any arguments we receive
        from TinyDB (``TinyDB(arg1, kwarg1=value, storage=...)``).

        In case of nested Middlewares, calling the instance as if it was a
        class results in calling ``__call__`` what initializes the next
        nested Middleware that itself will initialize the next Middleware and
        so on.
        """

        self.storage = self._storage_cls(*args, **kwargs)

        return self

    def __getattr__(self, name):
        """
        Forward all unknown attribute calls to the underlying storage, so we
        remain as transparent as possible.
        """

        return getattr(self.__dict__['storage'], name)


class CachingMiddleware(Middleware):
    """
    Add some caching to TinyDB.

    This Middleware aims to improve the performance of TinyDB by writing only
    the last DB state every :attr:`WRITE_CACHE_SIZE` time and reading always
    from cache.
    """

    #: The number of write operations to cache before writing to disc
    WRITE_CACHE_SIZE = 1000

    def __init__(self, storage_cls):
        # Initialize the parent constructor
        super().__init__(storage_cls)

        # Prepare the cache
        self.cache = None
        self._cache_modified_count = 0
        self._closed = False

    def read(self):
        if self._closed:
            raise ValueError('I/O operation on closed storage')

        if self.cache is None:
            # Empty cache: read from the storage
            self.cache = self.storage.read()

        # Return the cached data
        return self.cache

    def write(self, data):
        if self._closed:
            raise ValueError('I/O operation on closed storage')

        # Store data in cache
        self.cache = data
        self._cache_modified_count += 1

        # Check if we need to flush the cache
        if self._cache_modified_count >= self.WRITE_CACHE_SIZE:
            self.flush()

    def flush(self):
        """
        Flush all unwritten data to disk.
        """
        if self._closed:
            raise ValueError('I/O operation on closed storage')

        if self._cache_modified_count > 0:
            # Force-flush the cache by writing the data to the storage
            self.storage.write(self.cache)
            self._cache_modified_count = 0

    def close(self):
        if self._closed:
            return

        # Flush potentially unwritten data
        self.flush()

        # Let the storage clean up too
        self.storage.close()
        self._closed = True
        self.cache = None


# Marks a document that did not exist in an earlier version
_MISSING = object()


class HistoryMiddleware(Middleware):
    """
    Remember every earlier version of the database, and query it like the
    current one.

    Each write creates a new version, numbered from 0 for the data that was
    there when the database was opened. Only the changes are kept, but the
    history lives in memory and is lost when the database is closed.

    :param max_versions: How many versions to keep, or ``None`` for all
    """

    def __init__(self, storage_cls, max_versions: Optional[int] = None):
        super().__init__(storage_cls)

        if max_versions is not None and max_versions < 1:
            raise ValueError('max_versions must be at least 1')

        self.max_versions = max_versions
        # TinyDB changes the data it has read in place before writing it
        # back, so we need a copy of our own to see what has changed.
        self._current: Optional[dict] = None
        # For each version after the first: the time it was written and how
        # to go back to the version before it.
        self._undo: list[tuple[float, dict]] = []
        self._first = 0
        self._first_time: Optional[float] = None

    def read(self):
        data = self.storage.read()
        if self._current is None:
            # TinyDB may change what it reads before it writes, so this has
            # to be copied now.
            self._current = copy.deepcopy(data or {})
        return data

    def write(self, data):
        old = self._state()
        new = copy.deepcopy(data)
        self.storage.write(data)
        self._current = new

        # For every changed table, the documents as they were before
        patch: dict[str, Any] = {}
        for name in old.keys() | new.keys():
            old_table, new_table = old.get(name), new.get(name)

            if old_table == new_table:
                continue
            if old_table is None:
                patch[name] = None  # The table did not exist
                continue

            new_table = new_table or {}
            patch[name] = {
                doc_id: old_table.get(doc_id, _MISSING)
                for doc_id in old_table.keys() | new_table.keys()
                if old_table.get(doc_id, _MISSING)
                != new_table.get(doc_id, _MISSING)
            }

        self._undo.append((time.time(), patch))
        if self.max_versions is not None:
            while len(self._undo) >= self.max_versions:
                self._first_time = self._undo.pop(0)[0]
                self._first += 1

    @property
    def version(self) -> int:
        """
        The number of the current version.
        """
        return self._first + len(self._undo)

    @property
    def versions(self) -> list[tuple[int, float]]:
        """
        All versions that are kept, as ``(version, timestamp)`` pairs. The
        timestamp is the time of writing as given by :func:`time.time`, or
        ``None`` for version 0.
        """
        times: list = [self._first_time]
        times += [timestamp for timestamp, _ in self._undo]
        return list(enumerate(times, self._first))

    def as_of(self, version: int):
        """
        Get a copy of the database as it was in a version. It is a TinyDB
        instance in memory, so it supports all queries. Changing it does not
        change the history.

        Negative numbers count back from the current version, e.g. ``-1`` is
        the one before it.
        """
        from tinydb import TinyDB
        from tinydb.storages import MemoryStorage

        db = TinyDB(storage=MemoryStorage)
        db.storage.write(self._data_at(version))
        return db

    def history(self, table: str, doc_id: int) -> list[tuple[int, Any]]:
        """
        How a document has changed, as ``(version, document)`` pairs, oldest
        first. The document is ``None`` for the versions where it did not
        exist.
        """
        key = str(doc_id)
        doc = self._state().get(table, {}).get(key)
        # The document, and the oldest version known to have it
        changes = [(self.version, doc)]

        # Undoing write number `index` goes back to version first + index
        for index in reversed(range(len(self._undo))):
            changed = self._undo[index][1].get(table, _MISSING)
            if changed is _MISSING:
                continue
            if changed is not None:
                doc = changed.get(key, doc)
            if changed is None or doc is _MISSING:
                doc = None
            if doc != changes[-1][1]:
                changes.append((self._first + index, doc))
            else:
                changes[-1] = (self._first + index, doc)

        changes[-1] = (self._first, changes[-1][1])
        return [(version, copy.deepcopy(doc))
                for version, doc in reversed(changes)]

    def _state(self) -> dict:
        if self._current is None:
            self._current = copy.deepcopy(self.storage.read() or {})
        return self._current

    def _data_at(self, version: int) -> dict:
        if version < 0:
            version += self.version
        if not self._first <= version <= self.version:
            raise IndexError(
                f'Version {version} is not kept, only '
                f'{self._first} to {self.version}'
            )

        data = copy.deepcopy(self._state())
        for _, patch in reversed(self._undo[version - self._first:]):
            for name, docs in patch.items():
                if docs is None:
                    del data[name]
                    continue
                table = data.setdefault(name, {})
                for doc_id, doc in docs.items():
                    if doc is _MISSING:
                        del table[doc_id]
                    else:
                        table[doc_id] = copy.deepcopy(doc)
        return data

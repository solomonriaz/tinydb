import json
import random

import pytest

from tinydb import JSONStorage, Query, TinyDB
from tinydb.middlewares import CachingMiddleware, HistoryMiddleware
from tinydb.storages import MemoryStorage


@pytest.fixture
def db():
    return TinyDB(storage=HistoryMiddleware(MemoryStorage))


def test_as_of(db):
    users = db.table('users')
    ann = users.insert({'name': 'Ann', 'age': 30})
    users.insert({'name': 'Bob', 'age': 25})
    users.update({'age': 31}, doc_ids=[ann])
    users.remove(Query().name == 'Bob')

    assert db.storage.version == 4
    assert db.storage.as_of(0).tables() == set()
    old = db.storage.as_of(2).table('users')
    assert old.search(Query().age < 30) == [{'name': 'Bob', 'age': 25}]
    assert old.get(doc_id=ann) == {'name': 'Ann', 'age': 30}
    assert db.storage.as_of(-1).table('users').count(Query().age > 0) == 2
    assert db.storage.as_of(4).table('users').all() == users.all()


def test_history(db):
    table = db.table('t')
    doc_id = table.insert({'x': 1})
    table.insert({'other': True})
    table.update({'x': 2}, doc_ids=[doc_id])
    table.remove(doc_ids=[doc_id])
    db.drop_table('t')
    db.table('t').insert({'x': 3})

    assert db.storage.history('t', doc_id) == [
        (0, None), (1, {'x': 1}), (3, {'x': 2}), (4, None), (6, {'x': 3})
    ]
    assert db.storage.history('missing', 1) == [(0, None)]


def test_history_survives_changes_in_place():
    # TinyDB changes the data that MemoryStorage returns in place
    db = TinyDB(storage=HistoryMiddleware(MemoryStorage))
    db.insert({'tags': ['a']})
    db.update({'tags': ['a', 'b']})
    assert db.storage.as_of(1).all() == [{'tags': ['a']}]
    snapshot = db.storage.as_of(1)
    snapshot.update({'tags': []})
    assert db.storage.as_of(1).all() == [{'tags': ['a']}]


def test_matches_snapshots_after_random_changes(db):
    rng = random.Random(0)
    snapshots = [{}]
    for _ in range(300):
        table = db.table(rng.choice('ab'))
        action = rng.random()
        if action < 0.4 or not len(table):
            table.insert({'v': rng.randrange(5)})
        elif action < 0.7:
            table.update({'v': rng.randrange(5)},
                         doc_ids=[rng.choice(table.all()).doc_id])
        elif action < 0.95:
            table.remove(doc_ids=[rng.choice(table.all()).doc_id])
        else:
            db.drop_table(table.name)
        if db.storage.version == len(snapshots):
            snapshots.append(json.loads(json.dumps(db.storage.read())))

    for version, expected in enumerate(snapshots):
        assert db.storage.as_of(version).storage.read() == expected


def test_max_versions():
    db = TinyDB(storage=HistoryMiddleware(MemoryStorage, max_versions=3))
    for i in range(5):
        db.insert({'i': i})

    assert [v for v, _ in db.storage.versions] == [3, 4, 5]
    assert db.storage.versions[0][1] is not None
    assert len(db.storage.as_of(3)) == 3
    assert len(db.storage.as_of(-2)) == 3
    with pytest.raises(IndexError):
        db.storage.as_of(2)
    with pytest.raises(IndexError):
        db.storage.as_of(6)
    with pytest.raises(ValueError):
        HistoryMiddleware(MemoryStorage, max_versions=0)


def test_existing_file_is_version_zero(tmp_path):
    path = tmp_path / 'db.json'
    with TinyDB(path) as db:
        db.insert({'old': True})

    with TinyDB(path, storage=HistoryMiddleware(
            CachingMiddleware(JSONStorage))) as db:
        db.insert({'new': True})
        assert db.storage.versions[0] == (0, None)
        assert db.storage.as_of(0).all() == [{'old': True}]
        assert len(db) == 2

    with TinyDB(path) as db:
        assert len(db) == 2


def test_write_without_read():
    storage = HistoryMiddleware(MemoryStorage)()
    storage.write({'t': {'1': {'a': 1}}})
    assert storage.as_of(0).tables() == set()
    assert storage.as_of(1).table('t').all() == [{'a': 1}]

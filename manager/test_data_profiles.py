"""Workbench configuration for reusable TEST accounts and records."""

import sqlite3
from contextlib import closing
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator


Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
Target = Literal['app', 'ego']
Change = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$')]
DataValues = Annotated[list[Label], Field(min_length=1, max_length=20)]
LEGACY_DATA_LABELS = {
    'accounts': '测试账号',
    'stores': '测试范围',
    'records': '测试记录',
    'positions': '前置规则',
}


class TestDataProfile(BaseModel):
    model_config = ConfigDict(extra='forbid')

    name: Label
    product_line: Label
    environment: Literal['TEST'] = 'TEST'
    target: Target
    story_id: int = Field(gt=0)
    case_id: int | None = Field(default=None, gt=0)
    data_items: dict[Label, DataValues] = Field(default_factory=dict, max_length=20)
    allowed_changes: list[Change] = Field(default_factory=list, max_length=20)
    accounts: list[Label] = Field(default_factory=list, max_length=20)
    stores: list[Label] = Field(default_factory=list, max_length=20)
    records: list[Label] = Field(default_factory=list, max_length=20)
    positions: list[Label] = Field(default_factory=list, max_length=20)

    @model_validator(mode='after')
    def synchronize_legacy_fields(self):
        if 'data_items' not in self.model_fields_set:
            self.data_items = {label: getattr(self, field) for field, label in LEGACY_DATA_LABELS.items()
                               if getattr(self, field)}
        for field, label in LEGACY_DATA_LABELS.items():
            setattr(self, field, self.data_items.get(label, self.data_items.get(field, [])))
        return self


class TestDataProfiles:
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS test_data_profiles (
                story_id INTEGER NOT NULL, case_id INTEGER NOT NULL, target TEXT NOT NULL,
                profile TEXT NOT NULL, PRIMARY KEY (story_id, case_id, target))""")

    def list(self):
        with closing(sqlite3.connect(self.path)) as db:
            return [TestDataProfile.model_validate_json(row[0]) for row in db.execute(
                'SELECT profile FROM test_data_profiles ORDER BY story_id, target, case_id')]

    def save(self, profile):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""INSERT INTO test_data_profiles VALUES (?, ?, ?, ?)
                ON CONFLICT(story_id, case_id, target) DO UPDATE SET profile=excluded.profile""",
                       (profile.story_id, profile.case_id or 0, profile.target,
                        profile.model_dump_json(exclude=set(LEGACY_DATA_LABELS))))

    def delete(self, story_id, case_id, target):
        with closing(sqlite3.connect(self.path)) as db, db:
            return db.execute('DELETE FROM test_data_profiles WHERE story_id=? AND case_id=? AND target=?',
                              (story_id, case_id or 0, target)).rowcount == 1

    def match(self, story_id, target, case_id):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("""SELECT profile FROM test_data_profiles
                WHERE story_id=? AND target=? AND case_id IN (0, ?)
                ORDER BY case_id DESC LIMIT 1""", (story_id, target, case_id)).fetchone()
        return TestDataProfile.model_validate_json(row[0]).model_dump() if row else None

"""Annotation facade contracts remain lightweight and do not import models."""

from typing import Protocol


class AnnotationQueries(Protocol):
    def project(self, tx, project_id: str): ...


class AnnotationCommands(Protocol):
    def prepare(self, job, stopping): ...

"""Contract every subcommand of the single entry point CLI shares."""

from __future__ import annotations

import argparse
from abc import ABC, abstractmethod
from typing import ClassVar, TextIO


class CliCommand(ABC):
    name: ClassVar[str]
    help: ClassVar[str] = ""

    @abstractmethod
    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        pass

    @abstractmethod
    def execute(self, args: argparse.Namespace, stdout: TextIO) -> int:
        pass

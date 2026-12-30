"""Loads destination notes and their embeddings. Safe to run again."""

from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from trips.knowledge import embeddings, store


class Command(BaseCommand):
    help = "Load destination notes into the database and embed them."

    def add_arguments(self, parser):
        parser.add_argument("--path", type=Path, default=store.NOTES_DIR, help="folder of .json notes")
        parser.add_argument(
            "--if-demo", action="store_true", help="do nothing unless the free demo embeddings are configured"
        )

    def handle(self, *args, path, if_demo, **options):
        embedder = embeddings.make_embedder()
        if if_demo and not isinstance(embedder, embeddings.DemoEmbedder):
            self.stdout.write("notes not loaded automatically: run ingest_notes to load them")
            return
        if embedder is None:
            raise CommandError("Destination notes are off. Set EMBEDDING_PROVIDER to demo or bedrock.")
        try:
            counts = store.ingest(embedder, path)
        except store.NotesError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(
            f"{embedder.name}: {counts['added']} added, {counts['kept']} unchanged, {counts['removed']} removed"
        )
        if embedder.tokens is not None:
            self.stdout.write(f"embedding tokens reported by Bedrock: {embedder.tokens}")

"""How the activity embedder's failures read.

The embedder's implementation imports this error only, never labeling
application.
"""


class ActivityEmbeddingError(Exception):
    """The activity contexts were not embedded; the message is fixed and never
    holds the key."""

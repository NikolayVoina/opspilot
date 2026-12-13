"""python -m app.ingest: load runbooks/*.md into Weaviate. With --rollback: go back one version."""

import sys

from app.rag import client, ingest, load_chunks, rollback

if __name__ == "__main__":
    try:
        if "--rollback" in sys.argv:
            print(f"search now reads {rollback()}")
        else:
            print(f"ingested {ingest(load_chunks())} chunks")
    finally:
        client().close()

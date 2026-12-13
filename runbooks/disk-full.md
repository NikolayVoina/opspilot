# Disk full on a host

A filesystem is above 90 percent, or writes fail with 'No space left on device'.

## Diagnose

```bash
df -h
df -i
du -xh --max-depth=2 / | sort -h | tail -20
lsof +L1
```
If df -h shows free space but writes fail, inodes ran out: check df -i. lsof +L1 lists deleted files still held open by a process.

## Fix

Trim logs with journalctl --vacuum-size=500M, prune unused images with crictl rmi --prune, and fix log rotation. Truncate an open log file instead of deleting it, because deleting does not free the space until the process closes it.

## Escalate

Never delete database files or write-ahead logs. Page the database owner instead.

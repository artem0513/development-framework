def upload(selected, store, notify):
    rows = []
    for kind in sorted({kind for _, kind in selected}):
        for name, _ in [row for row in selected if row[1] == kind]:
            try:
                store(name, kind)
                rows.append((name, True))
            except OSError:
                rows.append((name, False))
    uploaded = [name for name, stored in rows if stored]
    notify(uploaded, [name for name, stored in rows if not stored])
    return uploaded

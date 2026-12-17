def upload(selected, store, notify):
    uploaded, failed = [], []
    for name, kind in selected:
        try:
            store(name, kind)
            uploaded.append(name)
        except OSError:
            failed.append(name)
    notify(uploaded, failed)
    return uploaded

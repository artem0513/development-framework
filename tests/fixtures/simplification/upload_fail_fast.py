def upload(selected, store, notify):
    uploaded = []
    for name, kind in selected:
        store(name, kind)
        uploaded.append(name)
    notify(uploaded, [])
    return uploaded

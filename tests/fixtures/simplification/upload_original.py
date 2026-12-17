def upload(selected, store, notify):
    names = []
    kinds = []
    for name, kind in selected:
        names.append(name)
        kinds.append(kind)
    results = {}
    for index in range(len(names)):
        name = names[index]
        try:
            store(name, kinds[index])
            results[name] = True
        except OSError:
            results[name] = False
    uploaded = []
    for index in range(len(names)):
        if results[names[index]]:
            uploaded.append(names[index])
    failed = []
    for index in range(len(names)):
        if not results[names[index]]:
            failed.append(names[index])
    notify(uploaded, failed)
    return uploaded

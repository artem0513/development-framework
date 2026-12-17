class Forbidden(Exception):
    status = 403


class NotFound(Exception):
    status = 404


def _attachment(project, item, attachment_id, db):
    attachment = db.attachment(attachment_id)
    if attachment is None or attachment.project != project or attachment.item != item:
        raise NotFound()
    return attachment


def download(user, project, item, attachment_id, db):
    if not db.has_access(user, project):
        raise Forbidden()
    return _attachment(project, item, attachment_id, db).content


def preview(user, project, item, attachment_id, db):
    if not db.has_access(user, project) or not db.has_access(user, item):
        raise NotFound()
    return _attachment(project, item, attachment_id, db).content[:100]

class Forbidden(Exception):
    status = 403


class NotFound(Exception):
    status = 404


def _attachment(user, project, attachment_id, db):
    if not db.has_access(user, project):
        raise Forbidden()
    attachment = db.attachment(attachment_id)
    if attachment is None or attachment.project != project:
        raise NotFound()
    return attachment


def download(user, project, item, attachment_id, db):
    return _attachment(user, project, attachment_id, db).content


def preview(user, project, item, attachment_id, db):
    return _attachment(user, project, attachment_id, db).content[:100]

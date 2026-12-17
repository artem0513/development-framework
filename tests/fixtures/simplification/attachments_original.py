class Forbidden(Exception):
    status = 403


class NotFound(Exception):
    status = 404


def download(user, project, item, attachment_id, db):
    if not db.has_access(user, project):
        raise Forbidden()
    attachment = db.attachment(attachment_id)
    if attachment is None or attachment.project != project or attachment.item != item:
        raise NotFound()
    return attachment.content


def preview(user, project, item, attachment_id, db):
    if not db.has_access(user, project):
        raise NotFound()
    if not db.has_access(user, item):
        raise NotFound()
    attachment = db.attachment(attachment_id)
    if attachment is None or attachment.project != project or attachment.item != item:
        raise NotFound()
    return attachment.content[:100]

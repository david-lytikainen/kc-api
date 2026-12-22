from collections import defaultdict

from sqlalchemy import bindparam, inspect, select, text
from sqlalchemy.orm.attributes import set_committed_value

from app.models import CommissionComment, CommissionRequest, CommissionStatusType, GalleryInquiry, GalleryInquiryComment, GalleryItem, GalleryItemImage, GalleryOrder, GalleryOrderComment, Role


def read_all(session, model, sql, parameters=None, *, populate_existing=False, with_images=False):
    statement = text(sql)
    parameters = dict(parameters or {})
    for name, value in parameters.items():
        if isinstance(value, (list, tuple, set)):
            if not value:
                return []
            parameters[name] = list(value)
            statement = statement.bindparams(bindparam(name, expanding=True))
    # from_statement maps handwritten SQL results to the existing writable models.
    statement = select(model).from_statement(statement).execution_options(populate_existing=populate_existing)
    rows = session.scalars(statement, parameters).all()
    if not rows:
        return rows

    if model in (CommissionRequest, GalleryOrder, GalleryInquiry):
        ids = {row.status_id for row in rows if row.status_id}
        statuses = read_all(session, CommissionStatusType, "select * from commission_statuses where id in :ids", {"ids": ids})
        by_id = {status.id: status for status in statuses}
        for row in rows:
            set_committed_value(row, "status", by_id.get(row.status_id))
    elif model in (CommissionComment, GalleryInquiryComment, GalleryOrderComment):
        ids = {row.author_role_id for row in rows}
        roles = read_all(session, Role, "select * from roles where id in :ids", {"ids": ids})
        by_id = {role.id: role for role in roles}
        for row in rows:
            set_committed_value(row, "author_role", by_id[row.author_role_id])
    elif model is GalleryItem and (with_images or populate_existing):
        images = read_all(session, GalleryItemImage, "select * from gallery_item_images where gallery_item_id in :ids order by gallery_item_id, display_order, id", {"ids": [row.id for row in rows]}, populate_existing=populate_existing)
        by_item = defaultdict(list)
        for image in images:
            by_item[image.gallery_item_id].append(image)
        for row in rows:
            set_committed_value(row, "images", by_item[row.id])
            for image in row.images:
                set_committed_value(image, "gallery_item", row)
    return rows


def read_one(session, model, sql, parameters=None, *, with_images=False):
    return next(iter(read_all(session, model, sql, parameters, with_images=with_images)), None)


def refresh(session, row):
    # Only the model's trusted table name is interpolated; values stay bound.
    model = type(row)
    session.flush()
    read_all(session, model, f"select * from {model.__tablename__} where id = :id", {"id": inspect(row).identity[0]}, populate_existing=True)

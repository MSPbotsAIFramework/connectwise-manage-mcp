"""Hand-written rows (not produced by gen_cw.py): two operations the generator leaves out.

1. PATCH on the vendors of a catalog item: the spec path is malformed ('.../vendors/{id}{id}'); it is sent to the real path.
2. POST of a new API key pair for a member: the only tool whose answer carries a secret (see generated_dispatch._secret_text).
"""
OPS = [
    {'name': 'cw_patch_procurement_catalog_by_parent_id_vendors_by_id',
     'method': 'PATCH',
     'path': '/procurement/catalog/{parentId}/vendors/{id}',
     'cls': 'write',
     'summary': 'Patch CatalogItem vendor',
     'params': [
         {'py': 'id', 'wire': 'id', 'loc': 'path', 'req': True, 'type': 'integer', 'item': None, 'enum': None, 'csv': False, 'desc': 'vendorId'},
         {'py': 'parent_id', 'wire': 'parentId', 'loc': 'path', 'req': True, 'type': 'integer', 'item': None, 'enum': None, 'csv': False, 'desc': 'catalogId'}],
     'body': {'kind': 'json', 'req': True, 'desc': 'JSON array body (JSON Patch operations: op, path, value)', 'ct': 'application/json'},
     'oid': 'patchProcurementCatalogByParentIdVendorsByIdById',
     'module': 'Procurement',
     'entity': 'catalog/vendors',
     'kind': 'update',
     'rs': 'CatalogVendors',
     'sp': '/procurement/catalog/{parentId}/vendors/{id}'},
    {'name': 'cw_post_system_members_by_member_identifier_tokens',
     'method': 'POST',
     'path': '/system/members/{memberIdentifier}/tokens',
     'cls': 'high_risk',
     'summary': 'Post Token',
     'params': [
         {'py': 'member_identifier', 'wire': 'memberIdentifier', 'loc': 'path', 'req': True, 'type': 'string', 'item': None, 'enum': None, 'csv': False, 'desc': 'memberIdentifier'}],
     'body': None,
     'oid': 'postSystemMembersByMemberIdentifierTokens',
     'module': 'System',
     'entity': 'members/tokens',
     'kind': 'secret',
     'tool': 'cw_system_member_token_create',
     'rs': '',
     'sp': '/system/members/{memberIdentifier}/tokens'},
]

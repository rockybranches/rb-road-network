-- Tenants: Rocky Branches platform customers get one workspace each.
--
-- tenant_id is the customer's rockybranches-auth user id, the id the platform
-- keys everything by (see src/rbnet/tenant.py). A workspace with a tenant_id
-- is that customer's, on every device they sign in from; the platform decides
-- whether they may use it. A workspace without one is a guest workspace,
-- opened only by its key, as before.
--
-- A tenant's workspace may also have a key_hash: a command-line key its owner
-- made on the map page. The key opens it only while the platform still says
-- the owner may use this service.

ALTER TABLE workspaces ADD COLUMN tenant_id TEXT;

CREATE UNIQUE INDEX workspaces_by_tenant ON workspaces (tenant_id) WHERE tenant_id IS NOT NULL;

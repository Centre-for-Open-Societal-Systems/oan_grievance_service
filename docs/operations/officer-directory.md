# Adding an officer from Keycloak and the Staff register

The Add Officer form searches Keycloak and fills itself in from the Staff register of the registry.
Code: `oan_grievance_service/services/staff_directory.py`.

| Endpoint                                                          | Returns                                                                 |
| ----------------------------------------------------------------- | ----------------------------------------------------------------------- |
| `GET /api/v1/officers/candidates?q=&include_keycloak=true&level=` | Grievance accounts and Keycloak users matching name, email or username  |
| `GET /api/v1/officers/candidates?keycloak_id=`                    | That Keycloak user with their Staff register values as grievance values |
| `POST /api/v1/officers` with `keycloak_id`                        | Links that Keycloak account and places the officer                      |

All need the permission that adding an officer needs.

## Who is listed

Only people who already hold the role on this app's Keycloak client: `Grievance Officer` (or
`Grievance Review Officer` for a Reviewer), and at the top level `Grievance Desk Head` as well. The
role must be assigned to the user directly: one that comes through a group or a composite role is not
listed. Give the role in Keycloak first; nothing here writes to Keycloak.

## Setup

Without this, the search returns `keycloak_error` with the accounts already in Grievance.

1. The login option needs `admin_client_id` and `admin_client_secret` (`OAN IAM Service`). Set them
   with `oan_auth_service`'s `POST /api/v1/admin/credentials` for the realm and application.
2. That client needs a service account with the `realm-management` roles `view-users` and
   `view-clients`. The same credentials are used to mirror role create and delete into Keycloak, which
   needs `manage-clients`: once an admin client is set, the caller's own token is no longer used for
   that.
3. The same service account needs a role on the registry's staff API that may read the Staff
   register (for example `da-registry-staff-portal: Data Supervisor`).
4. `Grievance Settings.da_registry_url` must point at the registry (the chart writes it).

## Field mapping

| Staff register                                              | Grievance                | Matching                                                                 |
| ----------------------------------------------------------- | ------------------------ | ------------------------------------------------------------------------ |
| `position`                                                  | designation              | Same name as an officer position, ignoring case and punctuation          |
| `department`                                                | department               | Same as a department's name or short name, ignoring case and punctuation |
| `region_code` / `zone_code` / `woreda_code` / `kebele_code` | area at the rung's level | Administrative area with the same code and level                         |
| `reports_to` (Staff ID)                                     | reports to               | The login with that Staff ID                                             |
| `mobile_number`                                             | phone                    | As is                                                                    |

Name and email come from Keycloak. Service categories are not in the register and are always chosen
by the admin. A value the register has that cannot be matched is shown to the admin, not guessed.

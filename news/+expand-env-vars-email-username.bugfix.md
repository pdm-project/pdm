Fix environment variable expansion in source URL credentials when the username contains `@` (e.g. an email address), so a `${VAR}` password placeholder is expanded instead of being sent literally.

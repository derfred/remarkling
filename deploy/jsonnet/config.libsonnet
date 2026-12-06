// Defaults for remarkling's Kubernetes objects. A deployment overrides what it
// needs and passes the result to objects():
//
//   local remarkling = import 'github.com/derfred/remarkling/deploy/jsonnet/main.libsonnet';
//   remarkling.objects(remarkling.config)
{
  name: 'remarkling',
  namespace: 'remarkling',

  // The release this library belongs to. `scripts/release.sh` bumps VERSION,
  // and the release workflow publishes the image under the same tag, so a
  // library pinned at tag vX.Y.Z always deploys image X.Y.Z.
  version: std.stripChars(importstr 'VERSION', ' \n'),
  image: 'ghcr.io/derfred/remarkling:' + self.version,

  // The library renders no Ingress: exposing the Service (Ingress, Gateway,
  // auth proxy) is the deployment's job. `host` is the public hostname it is
  // exposed under, if any; with the Service's in-cluster names it is the
  // default for MCP_ALLOWED_HOSTS. null: in-cluster names only.
  host: null,

  // Base URL of the upload links create_upload hands out (PUBLIC_URL), e.g.
  // 'https://remarkling.example.com'. null: taken from each MCP request
  // (X-Forwarded-Proto/-Host/-Prefix, else Host), which suits most proxies.
  // Set it when the proxy in front rewrites the host without forwarding it.
  publicUrl: null,

  // Every key of this Secret becomes an env var of both containers (see
  // inkbridge/config.py). Credentials: RM_DEVICE_TOKEN. Created by the platform.
  secretName: 'remarkling-secrets',

  // Postgres: DATABASE_URL from this Secret and key (the CloudNativePG
  // `<cluster>-app` Secret). null: no DATABASE_URL, i.e. SQLite on the volume.
  database: { secretName: 'postgres-app', key: 'uri' },

  // Plain, non-secret settings, as env vars of both containers, e.g.
  // { RETENTION_DAYS: '180' }. They win over
  // keys of the same name in `secretName`. Poller knobs: RM_NOTIFICATIONS_URL
  // (cloud websocket; 'off' for timer polling), POLL_FALLBACK_S, POLL_INTERVAL_S,
  // TEXT_INDEX ('off'), TEXT_INDEX_MAX_MB, TRANSCRIBER ('module:attr' of a
  // recognizer addon installed in the image; unset: no transcription).
  env: {},

  // DATA_DIR: the SQLite file when `database` is null, which needs
  // persistent: true; nothing with Postgres.
  storage: {
    persistent: false,  // persistent: true makes a PersistentVolumeClaim `claimName`
    size: '1Gi',  // the claim's request
    claimName: 'remarkling-data',
    storageClass: null,  // null: the cluster's default class
  },

  // With Postgres, a new pod must be ready for minReadySeconds without a break
  // before it replaces the old one; a rollout that gets nowhere in
  // progressDeadlineSeconds is marked as failed, and the old pod stays.
  // (SQLite: one pod at a time, so the old one is stopped first.)
  rollout: {
    minReadySeconds: 60,
    progressDeadlineSeconds: 300,
  },

  resources: {
    // Chromium renders, page PNGs and recently read files.
    server: {
      requests: { cpu: '100m', memory: '384Mi' },
      limits: { cpu: '2', memory: '1536Mi' },
    },
    poller: {
      requests: { cpu: '50m', memory: '256Mi' },
      limits: { cpu: '1', memory: '1Gi' },
    },
  },
}

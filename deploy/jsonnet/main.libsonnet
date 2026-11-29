// remarkling's Kubernetes objects, as a dependency-free jsonnet library.
//
//   local remarkling = import 'github.com/derfred/remarkling/deploy/jsonnet/main.libsonnet';
//   remarkling.objects(remarkling.config)
//
{
  config:: import 'config.libsonnet',

  objects(cfg):: (
    local labels = { 'app.kubernetes.io/name': cfg.name };
    // Not the server's name label: the poller's pods must match neither the Service nor the server's
    // Deployment.
    local pollerLabels = { 'app.kubernetes.io/name': cfg.name + '-poller' };
    local meta(name, labels) = { name: name, namespace: cfg.namespace, labels: labels };

    // The public host, and the Service's names for in-cluster MCP clients.
    local allowedHosts = (if cfg.host == null then [] else [cfg.host]) + [
      std.join('.', [cfg.name] + suffix)
      for suffix in [[], [cfg.namespace], [cfg.namespace, 'svc'], [cfg.namespace, 'svc', 'cluster', 'local']]
    ];
    local env =
      (if std.objectHas(cfg.env, 'MCP_ALLOWED_HOSTS') then []
       else [{ name: 'MCP_ALLOWED_HOSTS', value: std.join(',', allowedHosts) }])
      + (if cfg.publicUrl == null || std.objectHas(cfg.env, 'PUBLIC_URL') then []
         else [{ name: 'PUBLIC_URL', value: cfg.publicUrl }])
      + [{ name: k, value: cfg.env[k] } for k in std.objectFields(cfg.env)]
      // Deliberately not optional: a missing Secret or key stops the pods (CreateContainerConfigError).
      + [{
        name: 'DATABASE_URL',
        valueFrom: { secretKeyRef: { name: cfg.database.secretName, key: cfg.database.key } },
      }];

    local container(name, args, resources) = {
      name: name,
      image: cfg.image,
      args: args,
      securityContext: {
        allowPrivilegeEscalation: false,
        capabilities: { drop: ['ALL'] },
      },
      envFrom: [{ secretRef: { name: cfg.secretName } }],
      env: env,
      resources: resources,
    };

    // A new version replaces the old one only once it has been ready for a while: one that does not
    // start, or crashes soon after, leaves the old one running and the rollout marked as failed.
    local deployment(name, labels, container, volumes=[]) = {
      apiVersion: 'apps/v1',
      kind: 'Deployment',
      metadata: meta(name, labels { 'app.kubernetes.io/version': cfg.version }),
      spec: {
        replicas: 1,
        strategy: { type: 'RollingUpdate', rollingUpdate: { maxSurge: 1, maxUnavailable: 0 } },
        minReadySeconds: cfg.rollout.minReadySeconds,
        progressDeadlineSeconds: cfg.rollout.progressDeadlineSeconds,
        selector: { matchLabels: labels },
        template: {
          metadata: { labels: labels },
          spec: {
            securityContext: {
              runAsNonRoot: true,
              runAsUser: 1001,  // pwuser in the Playwright image (asserted in the Dockerfile)
              runAsGroup: 1001,
              fsGroup: 1001,
              seccompProfile: { type: 'RuntimeDefault' },
            },
            containers: [container],
          } + (if volumes == [] then {} else { volumes: volumes }),
        },
      },
    };

    [
      deployment(
        cfg.name,
        labels,
        container('server', ['inkbridge', 'serve', '--port', '8000'], cfg.resources.server) {
          ports: [{ name: 'http', containerPort: 8000, protocol: 'TCP' }],
          // Ready: the database answers. Alive: the process does, so that a database outage does not
          // restart it.
          readinessProbe: {
            httpGet: { path: '/readyz', port: 'http' },
            periodSeconds: 10,
            timeoutSeconds: 8,  // above the store's connect timeout
          },
          livenessProbe: {
            httpGet: { path: '/healthz', port: 'http' },
            initialDelaySeconds: 15,
            periodSeconds: 30,
            timeoutSeconds: 5,
          },
          // Requests keep arriving until the Service has dropped the pod.
          lifecycle: { preStop: { exec: { command: ['sleep', '5'] } } },
          volumeMounts: [{ name: 'shm', mountPath: '/dev/shm' }],
        },
        [{ name: 'shm', emptyDir: { medium: 'Memory', sizeLimit: '256Mi' } }],
      ),
      // On its own, so that it cannot take the server down.
      deployment(
        cfg.name + '-poller',
        pollerLabels,
        container('poller', ['python', '-m', 'inkbridge.poller'], cfg.resources.poller) {
          // Ready: it opened the database and runs (inkbridge/poller.py).
          readinessProbe: {
            exec: { command: ['test', '-f', '/tmp/poller-ready'] },
            periodSeconds: 10,
          },
        },
      ),
      {
        apiVersion: 'v1',
        kind: 'Service',
        metadata: meta(cfg.name, labels),
        spec: {
          type: 'ClusterIP',
          selector: labels,
          ports: [{ name: 'http', port: 80, targetPort: 'http', protocol: 'TCP' }],
        },
      },
    ]
  ),
}

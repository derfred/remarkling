<script>
  import Library from "./views/Library.svelte";
  import Doc from "./views/Doc.svelte";
  import Blobs from "./views/Blobs.svelte";
  import Blob from "./views/Blob.svelte";
  import Stats from "./views/Stats.svelte";
  import Screen from "./views/Screen.svelte";
  import TabBar from "./lib/TabBar.svelte";
  import Toast from "./lib/Toast.svelte";
  import { route } from "./lib/router.svelte.js";
</script>

<!-- Keyed so a new route or a reload remounts the view, which then fetches afresh. -->
{#key `${route.view}/${route.arg}/${route.n}`}
  {#if route.view === "doc" && route.arg}
    <Doc uuid={route.arg} />
  {:else if route.view === "blobs"}
    <Blobs />
  {:else if route.view === "blob" && route.arg}
    <Blob key={route.arg} />
  {:else if route.view === "screen"}
    <Screen />
  {:else if route.view === "stats"}
    <Stats />
  {:else}
    <Library folder={route.arg} />
  {/if}
{/key}
<TabBar />
<Toast />

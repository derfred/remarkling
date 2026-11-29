<script>
  import Badge from "./Badge.svelte";

  let { ink } = $props();
  const tone = $derived(ink?.status === "pushed" ? "ok" : "warn");
</script>

{#if ink}<Badge {tone}>{ink.status}</Badge>{/if}

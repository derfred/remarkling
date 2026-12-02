<script>
  // The tablet's screen while the user shares it: long polls /api/screen.png for each change.
  import Page from "./Page.svelte";
  import Header from "../lib/Header.svelte";
  import Empty from "../lib/Empty.svelte";
  import Button from "../lib/Button.svelte";
  import { AuthError, screen } from "../lib/api.js";

  let frame = $state(null); // { url, seq, cursor }
  let error = $state(null);
  let connecting = $state(true);
  let run = $state(0); // bumps to start over after an error

  $effect(() => {
    run;
    let stopped = false;
    let seq = null;
    (async () => {
      connecting = true;
      error = null;
      try {
        while (!stopped) {
          const next = await screen(seq);
          if (stopped) {
            URL.revokeObjectURL(next.url);
            break;
          }
          if (frame) URL.revokeObjectURL(frame.url);
          frame = next;
          seq = next.seq;
          connecting = false;
        }
      } catch (e) {
        if (!stopped && !(e instanceof AuthError)) error = e.message;
      }
    })();
    return () => { stopped = true; };
  });

  $effect(() => () => frame && URL.revokeObjectURL(frame.url));
</script>

<Header title="Screen" />

<Page>
  {#if error}
    <Empty>
      <p>{error}</p>
      <div class="mx-auto max-w-60"><Button onclick={() => run++}>Try again</Button></div>
    </Empty>
  {:else if !frame}
    <Empty>{connecting ? "Connecting to the tablet's screen share…" : ""}</Empty>
  {/if}
  {#if frame}
    <img src={frame.url} alt="The tablet's screen"
         class="mx-auto block max-h-[calc(100dvh-9rem)] w-auto max-w-full rounded-xl border border-line bg-white {error ? 'opacity-40' : ''}" />
  {/if}
</Page>

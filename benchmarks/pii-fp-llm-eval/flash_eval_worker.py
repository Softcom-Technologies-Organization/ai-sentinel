"""Local Flash GPU worker. The parent sends one JSON batch at a time through stdin."""

import json
import math
import sys
from pathlib import Path


def main():
    checkpoint = Path(sys.argv[1])
    # Use the same supplemental dependencies as the native benchmark, after the CUDA environment.
    sys.path.append(sys.argv[2])
    output = sys.stdout
    sys.stdout = sys.stderr  # Reserve the original stdout for the batch protocol.
    import torch
    from pplx_decider import Decider, LengthError

    # Keep CUDA allocations within dedicated VRAM on WDDM. A singleton that cannot
    # fit is retried in full by the serial Speedy pass.
    torch.cuda.set_per_process_memory_fraction(0.75, device=0)
    model = Decider.from_pretrained(checkpoint, device="cuda", fast=False)

    def judge(batch):
        try:
            responses = model.decide(batch)
        except (torch.OutOfMemoryError, LengthError) as exc:
            reason = "FLASH_CONTEXT_LIMIT" if isinstance(exc, LengthError) else "FLASH_GPU_MEMORY"
        else:
            if len(responses) != len(batch):
                raise ValueError("Flash response count mismatch")
            votes = []
            for response in responses:
                answer = response["answers"]["entity"]
                choice = answer["choice"]
                confidence = float(answer["probabilities"][choice])
                if (
                    choice not in ("valid", "false_detection")
                    or not math.isfinite(confidence)
                    or not 0 <= confidence <= 1
                ):
                    raise ValueError("Invalid Flash verdict")
                votes.append([choice == "valid", confidence, None])
            return votes
        # Release the failed forward pass before processing smaller batches.
        torch.cuda.empty_cache()
        if len(batch) == 1:
            return [[None, None, reason]]
        middle = len(batch) // 2
        return judge(batch[:middle]) + judge(batch[middle:])

    print("READY", file=output, flush=True)
    with torch.inference_mode():
        for line in sys.stdin:
            votes = judge(json.loads(line))
            print(json.dumps(votes, allow_nan=False), file=output, flush=True)


if __name__ == "__main__":
    main()

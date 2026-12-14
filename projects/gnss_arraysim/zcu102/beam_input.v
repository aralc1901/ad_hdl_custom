// AXIS Q2.14 -> ap_fifo signed 12-bit integer counts (floor(raw / 16)).
// Route=0 preserves the original independent generator captures.
`timescale 1ns/1ps
module beam_input (
  (* X_INTERFACE_IGNORE = "true" *) input wire [31:0] control,
  (* X_INTERFACE_IGNORE = "true" *) input wire enabled,
  (* X_INTERFACE_IGNORE = "true" *) input wire [31:0] source_data,
  (* X_INTERFACE_IGNORE = "true" *) input wire source_valid,
  (* X_INTERFACE_IGNORE = "true" *) output wire source_ready,
  (* X_INTERFACE_IGNORE = "true" *) input wire raw_ready,
  (* X_INTERFACE_IGNORE = "true" *) output wire raw_valid,
  (* X_INTERFACE_IGNORE = "true" *) output wire [23:0] fifo_data,
  (* X_INTERFACE_IGNORE = "true" *) output wire fifo_available,
  (* X_INTERFACE_IGNORE = "true" *) input wire fifo_read
);
  assign fifo_data = {source_data[31:20], source_data[15:4]};
  assign fifo_available = control[2] && !control[3] && enabled && source_valid;
  assign source_ready = control[2] ? (!control[3] && enabled && fifo_read) : raw_ready;
  assign raw_valid = !control[2] && source_valid;
endmodule

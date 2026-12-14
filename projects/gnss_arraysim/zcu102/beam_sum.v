// Queue whole 4-antenna I/Q snapshots and join equal sample indices.
// Each enabled branch can arrive at a different rate. Full queues propagate
// backpressure into the HLS pipeline. Disabled branches contribute zero.
`timescale 1ns/1ps
module beam_fifo (
  input wire clk, input wire resetn,
  (* X_INTERFACE_IGNORE = "true" *) input wire [127:0] data_in,
  (* X_INTERFACE_IGNORE = "true" *) input wire push,
  (* X_INTERFACE_IGNORE = "true" *) output wire space,
  (* X_INTERFACE_IGNORE = "true" *) output wire [127:0] data_out,
  (* X_INTERFACE_IGNORE = "true" *) output wire valid,
  (* X_INTERFACE_IGNORE = "true" *) input wire pop
);
  reg [127:0] memory [0:15];
  reg [3:0] wr = 0, rd = 0;
  reg [4:0] count = 0;
  wire put = push && space;
  wire get = pop && valid;
  assign space = count < 16;
  assign valid = count != 0;
  assign data_out = memory[rd];
  always @(posedge clk) begin
    if (!resetn) begin wr <= 0; rd <= 0; count <= 0; end
    else begin
      if (put) begin memory[wr] <= data_in; wr <= wr + 1'b1; end
      if (get) rd <= rd + 1'b1;
      case ({put,get})
        2'b10: count <= count + 1'b1;
        2'b01: count <= count - 1'b1;
        default: count <= count;
      endcase
    end
  end
endmodule

module beam_sum (
  input wire clk, input wire resetn,
  (* X_INTERFACE_IGNORE = "true" *) input wire [2:0] enabled,
  (* X_INTERFACE_IGNORE = "true" *) input wire [127:0] tone_data,
  (* X_INTERFACE_IGNORE = "true" *) input wire tone_write,
  (* X_INTERFACE_IGNORE = "true" *) output wire tone_space,
  (* X_INTERFACE_IGNORE = "true" *) input wire [127:0] gaussian_data,
  (* X_INTERFACE_IGNORE = "true" *) input wire gaussian_write,
  (* X_INTERFACE_IGNORE = "true" *) output wire gaussian_space,
  (* X_INTERFACE_IGNORE = "true" *) input wire [127:0] prn_data,
  (* X_INTERFACE_IGNORE = "true" *) input wire prn_write,
  (* X_INTERFACE_IGNORE = "true" *) output wire prn_space,
  (* X_INTERFACE_IGNORE = "true" *) output wire [127:0] snapshot,
  (* X_INTERFACE_IGNORE = "true" *) output wire snapshot_valid,
  (* X_INTERFACE_IGNORE = "true" *) input wire snapshot_ready
);
  wire [127:0] t, g, p;
  wire tv, gv, pv;
  wire take = snapshot_valid && snapshot_ready;
  beam_fifo ft(clk, resetn, tone_data, tone_write, tone_space, t, tv, take && enabled[0]);
  beam_fifo fg(clk, resetn, gaussian_data, gaussian_write, gaussian_space, g, gv, take && enabled[1]);
  beam_fifo fp(clk, resetn, prn_data, prn_write, prn_space, p, pv, take && enabled[2]);
  assign snapshot_valid = (|enabled) && (tv || !enabled[0]) &&
                          (gv || !enabled[1]) && (pv || !enabled[2]);
  genvar k;
  generate for (k=0; k<8; k=k+1) begin: component
    wire signed [15:0] a = enabled[0] ? t[16*k+:16] : 16'd0;
    wire signed [15:0] b = enabled[1] ? g[16*k+:16] : 16'd0;
    wire signed [15:0] c = enabled[2] ? p[16*k+:16] : 16'd0;
    wire signed [17:0] total = {{2{a[15]}},a} + {{2{b[15]}},b} + {{2{c[15]}},c};
    assign snapshot[16*k+:16] = total > 18'sd32767 ? 16'h7fff :
                              total < -18'sd32768 ? 16'h8000 : total[15:0];
  end endgenerate
endmodule

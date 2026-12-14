`timescale 1ns/1ps
module tb_beam_sum;
  reg clk=0; always #5 clk=~clk;
  reg resetn=0;
  reg [2:0] enabled=7;
  reg [127:0] td=0,gd=0,pd=0;
  reg tw=0,gw=0,pw=0,ready=0;
  wire ts,gs,ps,valid;
  wire [127:0] snapshot;
  beam_sum dut(clk,resetn,enabled,td,tw,ts,gd,gw,gs,pd,pw,ps,snapshot,valid,ready);
  reg [31:0] control=0, source=0;
  reg source_valid=1, raw_ready=0, fifo_read=0;
  wire source_ready,raw_valid,available;
  wire [23:0] converted;
  beam_input adapter(control, enabled[0],source,source_valid,source_ready,raw_ready,raw_valid,converted,available,fifo_read);
  wire [31:0] status,addr;
  wire write_en,cap_ready;
  reg [31:0] cap_control=0;
  stream_capture capture(clk,resetn,cap_control,status,valid,cap_ready,write_en,addr);
  integer accepted=0,mode=0,n;
  reg [127:0] held;
  function [127:0] pattern(input integer value);
    integer k;
    begin for(k=0;k<8;k=k+1) pattern[16*k+:16]=value+k; end
  endfunction
  task tick; begin @(posedge clk); #1; end endtask
  task reset;
    begin
      @(negedge clk); resetn=0;tw=0;gw=0;pw=0;ready=0;cap_control=0;
      tick; @(negedge clk); resetn=1;accepted=0;
    end
  endtask
  always @(posedge clk) if (resetn && valid && ready) begin
    if(mode==0) begin
      for(integer k=0;k<8;k=k+1)
        if($signed(snapshot[16*k+:16]) != 600+3*accepted+3*k)
          $fatal(1,"misaligned sum at %0d component %0d",accepted,k);
    end
    if(mode==1 && snapshot !== pattern(100+accepted)) $fatal(1,"isolated branch mismatch");
    if(mode==2 && snapshot !== {8{16'h7fff}}) $fatal(1,"positive saturation");
    if(mode==3 && snapshot !== {8{16'h8000}}) $fatal(1,"negative saturation");
    if(mode==4 && (addr != 4*accepted || !write_en)) $fatal(1,"snapshot BRAM address/write");
    accepted=accepted+1;
  end
  initial begin #100000; $fatal(1,"watchdog"); end
  initial begin
    reset;
    source=32'h8000fff0; #1;
    if(converted !== 24'h800fff || !raw_valid || available) $fatal(1,"input conversion/raw route");
    raw_ready=1; #1; if(!source_ready) $fatal(1,"raw ready");
    control=4; #1; if(raw_valid || !available || source_ready) $fatal(1,"beam route");
    fifo_read=1; #1; if(!source_ready) $fatal(1,"FIFO ready");
    control=12; #1; if(source_ready || available) $fatal(1,"reset isolation");
    control=0;
    // Fill fastest source while slowest source has not arrived.
    for(n=0;n<16;n=n+1) begin
      @(negedge clk);td=pattern(100+n);tw=1; tick;
    end
    @(negedge clk);tw=0; #1;
    if(ts || valid) $fatal(1,"full FIFO or premature join");
    td=pattern(999);tw=1;tick; // full FIFO must reject this word
    @(negedge clk);tw=0;
    for(n=0;n<16;n=n+1) begin
      @(negedge clk);gd=pattern(200+n);gw=1;tick;
      @(negedge clk);gw=0;pd=pattern(300+n);pw=1;tick;
      @(negedge clk);pw=0;#1;held=snapshot;
      repeat(3) tick;
      if(!valid || snapshot!==held) $fatal(1,"changed under backpressure");
      @(negedge clk);ready=1;tick;
      @(negedge clk);ready=0;
    end
    if(accepted!=16) $fatal(1,"sum transfer count");
    for(integer branch=0;branch<3;branch=branch+1) begin
      reset;enabled=1<<branch;mode=1;
      for(n=0;n<40;n=n+1) begin
        @(negedge clk);td=pattern(100+n);gd=td;pd=td;
        tw=enabled[0];gw=enabled[1];pw=enabled[2];tick;
        @(negedge clk);tw=0;gw=0;pw=0;ready=1;tick;
        @(negedge clk);ready=0;
      end
      if(accepted!=40) $fatal(1,"single count/wrap");
    end
    for(integer signcase=2;signcase<=3;signcase=signcase+1) begin
      reset;enabled=7;mode=signcase;
      @(negedge clk);td={8{signcase==2 ? 16'd30000 : -16'sd30000}};gd=td;pd=td;tw=1;gw=1;pw=1;tick;
      @(negedge clk);tw=0;gw=0;pw=0;ready=1;tick;
      if(accepted!=1) $fatal(1,"saturation count");
    end
    reset;enabled=1;mode=4;
    cap_control=(3<<16)|1;tick;
    @(negedge clk);cap_control=(3<<16);ready=cap_ready;
    for(n=0;n<3;n=n+1) begin
      @(negedge clk);td=pattern(n);tw=1;tick;
      @(negedge clk);tw=0;ready=cap_ready;tick;
      @(negedge clk);ready=cap_ready;
    end
    if(accepted!=3 || !status[11] || cap_ready || status[10:0]!=3) $fatal(1,"capture completion");
    $display("PASS beam: conversion, ordering, skew, full, pause, masks, reset, saturation, capture");
    $finish;
  end
endmodule

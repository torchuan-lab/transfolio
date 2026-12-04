# Attention Is All You Need

A machine translation architecture based on attention, with an encoder and an autoregressive decoder.
Multiple attention heads operate on learned projections. Positional encodings supply sequence information outside the attention operation.
The experiments report 28.4 BLEU for WMT 2014 English-to-German and 41.8 BLEU for English-to-French. The base and big configurations use six layers in each stack.
The paper compares translation systems and reports training cost. Full self-attention grows quadratically with input length. Restricted neighborhoods are discussed as a possible way to handle long sequences.

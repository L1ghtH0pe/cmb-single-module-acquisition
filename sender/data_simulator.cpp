#include "sender/data_simulator.h"

namespace cmb::sender {

cmb::proto::Frame make_frame(std::uint64_t frame_id, std::uint64_t timestamp_ns, std::uint16_t module_id) {
    cmb::proto::Frame frame;
    frame.payload.resize(cmb::proto::kChannelCount);
    fill_frame(frame, frame_id, timestamp_ns, module_id);
    return frame;
}

std::int32_t simulated_sample(std::uint64_t frame_id, std::size_t channel) {
    // Counts up on even channels and is bit-inverted on odd ones, so both signs and the
    // two's-complement path are exercised.
    const auto base = static_cast<std::uint32_t>(frame_id + channel);
    return static_cast<std::int32_t>((channel & 1) ? ~base : base);
}

void fill_frame(cmb::proto::Frame& frame, std::uint64_t frame_id, std::uint64_t timestamp_ns, std::uint16_t module_id,
                std::uint16_t sample_rate_hz) {
    frame.header = {};
    frame.header.module_id = module_id;
    frame.header.sample_rate_hz = sample_rate_hz;
    frame.header.frame_id = frame_id;
    frame.header.timestamp_ns = timestamp_ns;
    if (frame.payload.size() != cmb::proto::kChannelCount) {
        frame.payload.resize(cmb::proto::kChannelCount);
    }
    for (std::size_t channel = 0; channel < frame.payload.size(); ++channel) {
        frame.payload[channel] = simulated_sample(frame_id, channel);
    }
}

std::uint64_t normalize_seed(std::uint64_t seed) {
    return seed == 0 ? 1 : seed;
}

std::uint64_t xorshift64star(std::uint64_t& state) {
    state ^= state >> 12;
    state ^= state << 25;
    state ^= state >> 27;
    return state * 0x2545F4914F6CDD1DULL;
}

std::uint64_t reproducible_timestamp_ns(std::uint64_t frame_id, std::uint16_t sample_rate_hz) {
    return frame_id * 1'000'000'000ULL / sample_rate_hz;
}

void fill_frame_reproducible(cmb::proto::Frame& frame, std::uint64_t frame_id, std::uint16_t module_id,
                             std::uint16_t sample_rate_hz, bool random, std::uint64_t& rng_state) {
    fill_frame(frame, frame_id, reproducible_timestamp_ns(frame_id, sample_rate_hz), module_id, sample_rate_hz);
    if (random) {
        for (auto& sample : frame.payload) {
            sample = static_cast<std::int32_t>(static_cast<std::uint32_t>(xorshift64star(rng_state) >> 32));
        }
    }
}

}  // namespace cmb::sender

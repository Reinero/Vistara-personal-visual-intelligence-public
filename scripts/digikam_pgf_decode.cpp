#include <array>
#include <cstdio>
#include <cstring>
#include <cstdint>
#include <vector>

#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#endif

#include "PGFimage.h"

namespace
{
constexpr size_t maxInput = 4 * 1024 * 1024;

int decode(std::vector<uint8_t>& input, size_t size)
{
    if (size < 24 || size > maxInput || std::memcmp(input.data(), "PGF", 3) != 0)
        return 1;

    try
    {
        pgf::CPGFMemoryStream stream(input.data(), size);
        pgf::CPGFImage image;
        image.ConfigureDecoder(false);
        image.Open(&stream);
        const uint32_t width = image.Width();
        const uint32_t height = image.Height();
        if (!width || !height || width > 2048 || height > 2048 ||
            image.Channels() != 4 || image.BPP() != 32)
            return 1;

        std::vector<uint8_t> pixels(static_cast<size_t>(width) * height * 4);
        int channelMap[] = {0, 1, 2, 3};
        image.Read();
        image.GetBitmap(width * 4, pixels.data(), 32, channelMap);
        const std::array<uint32_t, 2> dimensions = {width, height};
        if (std::fwrite(dimensions.data(), sizeof(uint32_t), 2, stdout) != 2)
            return 1;
        return std::fwrite(pixels.data(), 1, pixels.size(), stdout) == pixels.size() ? 0 : 1;
    }
    catch (...)
    {
        return 1;
    }
}
}

int main(int argc, char** argv)
{
#ifdef _WIN32
    _setmode(_fileno(stdin), _O_BINARY);
    _setmode(_fileno(stdout), _O_BINARY);
#endif
    std::vector<uint8_t> input(maxInput + 1);
    if (argc == 1)
        return decode(input, std::fread(input.data(), 1, input.size(), stdin));
    if (argc != 2 || std::strcmp(argv[1], "--resident") != 0)
        return 1;

    for (;;)
    {
        uint32_t size = 0;
        const size_t prefix = std::fread(&size, 1, sizeof(size), stdin);
        if (prefix == 0 && std::feof(stdin))
            return 0;
        if (prefix != sizeof(size) || size > maxInput ||
            std::fread(input.data(), 1, size, stdin) != size ||
            decode(input, size) || std::fflush(stdout))
            return 1;
    }
}

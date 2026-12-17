CXXFLAGS ?= -O3 -march=native -ffast-math -std=c++20 -Wall -Wextra
RTLSDR ?= $(shell /sbin/ldconfig -p | awk '/librtlsdr\.so/ {print $$NF; exit}')

lora-engine: engine/main.cpp engine/channel.hpp engine/phy.hpp
	$(CXX) $(CXXFLAGS) -o $@.new engine/main.cpp $(RTLSDR) -lpthread && mv $@.new $@

test: lora-engine
	.venv/bin/python -m unittest discover -s tests -v

clean:
	rm -f lora-engine
.PHONY: test clean
